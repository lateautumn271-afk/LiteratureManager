import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { createPortal } from "react-dom";
import {
  ChevronRight,
  Copy,
  Ellipsis,
  FileSearch,
  FileText,
  FolderOpen,
  FolderSearch,
  FolderTree,
  Hash,
  ListChecks,
  Plus,
  RefreshCw,
  ScanLine,
  Search,
  Settings2,
  Sparkles,
  Trash2,
  Type,
  Unlink,
  X,
  Zap,
} from "lucide-react";
import { ApiError, api } from "../api";
import ActivityBar from "../components/ActivityBar";
import CollapsibleBar from "../components/CollapsibleBar";
import { ContextMenu, copyText, useContextMenu, type MenuItem } from "../components/ContextMenu";
import EmptyState from "../components/EmptyState";
import { useLayoutSlot } from "../components/LayoutRegistry";
import MigrateLibraryModal from "../components/MigrateLibraryModal";
import ModuleGrid, { type GridHandle, type GridPreset } from "../components/ModuleGrid";
import { PlanInspector } from "../components/PlanInspector";
import PopoverMenu, { type PopoverEntry } from "../components/PopoverMenu";
import { TaskProgressBar, formatDuration } from "../components/TaskProgressBar";
import VirtualRows from "../components/VirtualRows";
import useMultiSelect from "../hooks/useMultiSelect";
import { playSound } from "../sound";
import { followTask } from "../tasks";
import type {
  AdoptProbe,
  AdoptStatus,
  ApplyResultPayload,
  BrowseFile,
  LibraryBrowsePayload,
  LibraryEntry,
  LibraryRemovePayload,
  LibraryWork,
  LibraryWorkFile,
  LibraryWorksPayload,
  PlanPayload,
  TaskSnapshot,
  TaskStartPayload,
  ZoteroExportPayload,
  ZoteroMatch,
  ZoteroStatusPayload,
} from "../types";
import { useT } from "../i18n";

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
const MAX_BATCH_FILES = 2000;

/** 「已入库」多选快照：跨页、跨搜索都要留得住的东西。 */
interface SelectedWork {
  work_id: number;
  doi: string | null;
  title: string | null;
  /** 本地 PDF 的绝对路径；这篇文献没有任何文件时为 null。 */
  abs_path: string | null;
  /**
   * V4.3.1-W43B：跨库迁移要用的 `work_key`。
   *
   * 服务端的 `get_work_by_key` 认 DOI，也认 `fp:`/`cnki:` 这类带命名空间的标识；
   * 所以这里优先用真 DOI，没有就退回指纹——否则中文文献永远迁不动。
   */
  work_key?: string;
}

/** 「目录浏览」多选快照：一个 PDF 文件。 */
interface SelectedPdf {
  rel_path: string;
  name: string;
  abs_path: string;
}

const KIND_LABEL: Record<string, string> = { dedup: "去重", organize: "整理" };

/**
 * V3.2-W15：中文文献的外部标识。键与 `works.external_ids_json` 一一对应——
 * 这些编号是**数据**，不进字典；只有平台的显示名走 `t()`（万方 / 维普 是
 * 中文品牌名，英文界面下要换写法）。顺序固定，免得同一篇文献在不同的刷新
 * 里徽章位置乱跳。
 */
const EXTERNAL_ID_LABELS: Record<string, string> = {
  cstr: "CSTR",
  cnki_id: "CNKI",
  wanfang_id: "万方",
  vip_id: "维普",
  arxiv: "arXiv",
  pmid: "PMID",
};

const EXTERNAL_ID_ORDER = ["cstr", "cnki_id", "wanfang_id", "vip_id", "arxiv", "pmid"];

/** Only the ids that carry a value, in the canonical order, unknowns last. */
function externalIdEntries(work: LibraryWork): Array<[string, string]> {
  const ids = work.external_ids ?? {};
  const known = EXTERNAL_ID_ORDER.filter((key) => String(ids[key] ?? "").trim() !== "");
  const extra = Object.keys(ids)
    .filter((key) => !EXTERNAL_ID_ORDER.includes(key))
    .sort();
  return [...known, ...extra].map((key) => [key, String(ids[key]).trim()] as [string, string]);
}

const LANGUAGE_LABEL: Record<string, string> = { zh: "中文", en: "英文" };

/**
 * V3.1-W9：锁冲突的原文（``stage-2 batch is running``）是写给日志看的。
 * 一次入库扫描 + 页面浏览同时发生时，用户该看到的是"正在扫描，稍等"，
 * 而不是一句英文断言；其它错误原样透出，免得把真正的失败也糊掉。
 */
function friendlyError(
  caught: unknown,
  t: (key: string, vars?: Record<string, string | number>) => string,
): string {
  const code = caught instanceof ApiError ? caught.code : "";
  const detail = caught instanceof Error ? caught.message : String(caught);
  const text = `${code} ${detail}`.toLowerCase();
  if (code === "E_ADOPT_BUSY" || text.includes("adoption scan is running")) {
    return t("入库扫描正在进行，稍等一下再试");
  }
  if (text.includes("stage-2 batch is running")) {
    return t("下载批次正在运行，稍等一下再试");
  }
  if (code === "E_DB_LOCKED") {
    return t("数据库正被其它任务占用，稍等一下再试");
  }
  // V3.4-W20：取消登记在扫描/整理期间会被拒；这不是"库有问题"，是"等一会儿"。
  if (code === "E_DB_BUSY" || text.includes("a scan or plan is running")) {
    return t("入库扫描或整理任务正在运行，稍等一下再试");
  }
  return detail || t("操作失败");
}

/** Rows per page. 6,316 works at 300/page was still a 300-row DOM and a slow
 *  first paint; 100 keeps a page under 10 ms and the pager does the rest. */
const PAGE_SIZE = 100;

const PRESETS: GridPreset[] = [
  {
    id: "balanced",
    label: "均衡",
    hint: "左列表撑满 · 右详情+维护",
    sizes: {
      toolbar: { w: 12, h: 1 },
      list: { w: 8, h: 3 },
      detail: { w: 4, h: 2 },
      maintenance: { w: 4, h: 1 },
      directory: { w: 12, h: 4 },
    },
  },
  {
    id: "list",
    label: "列表优先",
    hint: "宽表 + 下方并排",
    sizes: {
      toolbar: { w: 12, h: 1 },
      list: { w: 12, h: 4 },
      detail: { w: 6, h: 2 },
      maintenance: { w: 6, h: 2 },
      directory: { w: 12, h: 5 },
    },
  },
  {
    id: "detail",
    label: "详情优先",
    hint: "左列表 7 · 右详情/维护 5",
    sizes: {
      toolbar: { w: 12, h: 1 },
      list: { w: 7, h: 4 },
      detail: { w: 5, h: 3 },
      maintenance: { w: 5, h: 2 },
      directory: { w: 12, h: 3 },
    },
  },
];

function sha12(value: string): string {
  return value.slice(0, 12);
}

/** 入库阶段码 → 中文。``walk`` 是 Wave 12 新增的清点阶段，裸码看不出含义。 */
const ADOPT_PHASE_LABEL: Record<string, string> = {
  walk: "清点文件",
  A: "扫描正文",
  B1: "补齐书目",
  B2: "反查 DOI",
};

function adoptPhaseLabel(
  phase: string,
  t: (key: string, vars?: Record<string, string | number>) => string,
): string {
  return t(ADOPT_PHASE_LABEL[phase] ?? phase);
}

function dirname(relPath: string): string {
  const index = relPath.lastIndexOf("/");
  return index < 0 ? "" : relPath.slice(0, index);
}

/**
 * V3.3-W19：「OpenAlex 额度已限流」徽章的 tooltip。
 *
 * 补全阶段被 429 挡下来时，界面最不该做的是安静地把数字变小。徽章说清"换源
 * 了"，tooltip 再把每个源各自命中多少摊开——这样"补得少"与"源没数据"能分开看。
 */
function openAlexSourceHint(
  sources: Record<string, number> | undefined,
  t: (key: string, vars?: Record<string, string | number>) => string,
): string {
  const headline = t("OpenAlex 额度已限流，已自动切换免费源（Crossref / Europe PMC / DataCite）接力完成");
  const entries = Object.entries(sources ?? {}).filter(([, count]) => count);
  if (!entries.length) return headline;
  return `${headline} · ${entries.map(([name, count]) => `${name} ${count}`).join(" · ")}`;
}

function humanSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1048576) return `${Math.round(bytes / 1024)} KB`;
  if (bytes < 1073741824) return `${(bytes / 1048576).toFixed(1)} MB`;
  return `${(bytes / 1073741824).toFixed(2)} GB`;
}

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

  /* V3.3 Wave 17：Zotero 只读联动。匹配表按库加载一次；导出的文件落在
     portable_root/reports/ 下，推送只走 Zotero 自己的本地 connector。 */
  const [zotero, setZotero] = useState<ZoteroStatusPayload | null>(null);
  const [zoteroMatches, setZoteroMatches] = useState<Record<string, ZoteroMatch>>({});
  const [zoteroPanel, setZoteroPanel] = useState(false);
  const [zoteroBusy, setZoteroBusy] = useState(false);
  const [zoteroNote, setZoteroNote] = useState("");
  const [zoteroFormat, setZoteroFormat] = useState<"bib" | "ris">("bib");
  const [zoteroIncremental, setZoteroIncremental] = useState(true);
  const [zoteroExported, setZoteroExported] = useState<ZoteroExportPayload | null>(null);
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
  const [plan, setPlan] = useState<PlanPayload | null>(null);
  const [planBusy, setPlanBusy] = useState(false);
  const [planStep, setPlanStep] = useState("");
  // 生成计划与执行计划共用一条后台任务通道：同一时刻只有一个能持有数据库。
  const [planTask, setPlanTask] = useState<TaskSnapshot | null>(null);
  const [applyTask, setApplyTask] = useState<TaskSnapshot | null>(null);
  const [aborting, setAborting] = useState(false);
  const detachRef = useRef<(() => void) | null>(null);
  const [applyOpen, setApplyOpen] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  // V3.1-W9：执行失败的原因必须留在对话框里；成功则必须在维护卡里留一条
  // 不可忽视的绿条——顶栏提示 4 秒就淡出，用户往往正好错过。
  const [applyError, setApplyError] = useState("");
  const [applyResult, setApplyResult] = useState<
    {
      kind: string;
      count: number;
      skippedUnchanged: number;
      total?: number;
      cancelled?: boolean;
      remaining?: number;
    } | null
  >(null);
  const [mode, setMode] = useState<"works" | "browse">("works");
  const [browsePath, setBrowsePath] = useState("");
  const [browse, setBrowse] = useState<LibraryBrowsePayload | null>(null);
  const [browseBusy, setBrowseBusy] = useState(false);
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
  const browseWrapRef = useRef<HTMLDivElement>(null);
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
  /** 吞掉划选结束后浏览器补的那一次 click。返回真表示"这次 click 已经处理"。 */
  const consumeSuppressedClick = useCallback(() => {
    if (!suppressNextClickRef.current) return false;
    suppressNextClickRef.current = false;
    return true;
  }, []);
  /** Zotero 面板的作用域：非空时只导出/直推这些 work_id，空表示整库。 */
  const [zoteroScope, setZoteroScope] = useState<number[] | null>(null);
  const [probe, setProbe] = useState<AdoptProbe | null>(null);
  const [adoptOpen, setAdoptOpen] = useState(false);
  const [adoptStatus, setAdoptStatus] = useState<AdoptStatus | null>(null);
  const [adoptEnrich, setAdoptEnrich] = useState(false);
  const [adoptResolve, setAdoptResolve] = useState(false);
  const [adoptError, setAdoptError] = useState("");
  // Wave 13.1: a slow disk keeps the POST open long enough for a second
  // click to lose the race and come back as 409 E_ADOPT_BUSY.
  const [adoptStarting, setAdoptStarting] = useState(false);
  /* V3.4.1：中止必须"按下去就有反应"。后端要等当前网络请求返回、当前批次落盘
     才能真的停下，所以按钮先乐观切到「正在中止…」，再由 `adopt.cancelling`
     接管；两者任一为真即视为取消中。 */
  const [adoptCancelPending, setAdoptCancelPending] = useState(false);
  const [cancelWaitMs, setCancelWaitMs] = useState(0);
  const cancelRequestedAtRef = useRef(0);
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

  // 组件卸载必须真的断开 SSE：否则服务端会为了一个已经消失的页面一直轮询。
  useEffect(() => () => detachRef.current?.(), []);

  /** 把「跟着这个任务」这件事收在一处：同一时刻只跟一条流。 */
  const follow = useCallback((taskId: string, onSettled: (snapshot: TaskSnapshot | null) => void) => {
    detachRef.current?.();
    detachRef.current = followTask(taskId, {
      onSnapshot: (snapshot) => {
        if (snapshot.kind === "plan") setPlanTask(snapshot);
        else setApplyTask(snapshot);
      },
      onSettled: (snapshot) => {
        detachRef.current = null;
        setAborting(false);
        onSettled(snapshot);
      },
    });
  }, []);

  /** 中止：后端逐动作检查取消标志，已落盘的不回滚、未开始的不动。 */
  const abortTask = useCallback(
    async (taskId: string | undefined) => {
      if (!taskId) return;
      setAborting(true);
      try {
        await api.post(`/api/tasks/${encodeURIComponent(taskId)}/cancel`, {});
      } catch (caught) {
        setAborting(false);
        onNotice(friendlyError(caught, t));
      }
    },
    [onNotice, t],
  );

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

  // V3.1-W9：页面刷新后如果后台还有入库扫描在跑，必须立刻把进度条与「中止」
  // 显示出来——否则用户只看到一张"空库"，会重新点一次入库，两个扫描抢锁。
  useEffect(() => {
    let alive = true;
    void api
      .get<AdoptStatus>("/api/libraries/adopt/status")
      .then((payload) => {
        if (!alive || !payload.running) return;
        setAdoptStatus(payload);
        setAdoptOpen(true);
      })
      .catch(() => undefined);
    return () => {
      alive = false;
    };
  }, []);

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

  const loadProbe = useCallback(async () => {
    if (!libId) {
      setProbe(null);
      return;
    }
    try {
      const payload = await api.get<AdoptProbe>(
        `/api/libraries/${encodeURIComponent(libId)}/unindexed-probe`,
      );
      setProbe(payload);
    } catch {
      setProbe(null);
    }
  }, [libId]);

  useEffect(() => {
    void loadProbe();
  }, [loadProbe]);

  const refreshAfterAdopt = useCallback(async () => {
    await loadWorks();
    await loadProbe();
    onChanged();
  }, [loadWorks, loadProbe, onChanged]);

  useEffect(() => {
    if (!adoptStatus?.running) return;
    const timer = window.setInterval(() => {
      void api
        .get<AdoptStatus>("/api/libraries/adopt/status")
        .then((payload) => {
          setAdoptStatus(payload);
          if (!payload.running) {
            window.clearInterval(timer);
            setAdoptCancelPending(false);
            // 一次入库扫描是"完成了"而不是"点了什么"：这里给 success 音。
            playSound(payload.error ? "warn" : "success");
            void refreshAfterAdopt();
          }
        })
        .catch(() => undefined);
    }, 1200);
    return () => window.clearInterval(timer);
  }, [adoptStatus?.running, refreshAfterAdopt]);

  /* V3.4.1：取消一旦被受理，界面必须"活着"——「已等待 3s」得真的在动。
     权威值来自后端 `cancel_elapsed_ms`；乐观阶段（POST 还没回来）先按本地按下
     的时刻自己走秒，这样即使后端要等 10 秒网络超时，用户也立刻看到时间在走。 */
  const adoptCancelLive = Boolean(
    adoptStatus?.running && (adoptCancelPending || adoptStatus?.cancelling),
  );
  useEffect(() => {
    if (!adoptCancelLive) {
      setCancelWaitMs(0);
      return undefined;
    }
    const startedAt = cancelRequestedAtRef.current || Date.now();
    const tick = () => setCancelWaitMs(Math.max(0, Date.now() - startedAt));
    tick();
    const timer = window.setInterval(tick, 500);
    return () => window.clearInterval(timer);
  }, [adoptCancelLive]);

  const startAdopt = useCallback(
    async (enrichOnly = false) => {
      if (!libId || adoptStarting) return;
      setAdoptError("");
      setAdoptStarting(true);
      setAdoptCancelPending(false);
      cancelRequestedAtRef.current = 0;
      try {
        const payload = await api.post<{ ok: boolean; status: AdoptStatus }>(
          `/api/libraries/${encodeURIComponent(libId)}/adopt`,
          {
            workers: 6,
            enrich_bib: adoptEnrich,
            resolve_doi: adoptResolve,
            enrich_only: enrichOnly,
          },
        );
        setAdoptStatus(payload.status);
        setAdoptOpen(true);
      } catch (caught) {
        // Wave 13.1: "already running" is not a failure to report and forget —
        // adopt the live status so the bar and the 中止 button appear, instead
        // of leaving a start button that can only ever answer 409 again.
        const code = caught instanceof ApiError ? caught.code : "";
        if (code === "E_ADOPT_BUSY") {
          try {
            const live = await api.get<AdoptStatus>("/api/libraries/adopt/status");
            if (live.running) {
              setAdoptStatus(live);
              setAdoptOpen(true);
              return;
            }
          } catch {
            /* the plain message below is still better than nothing */
          }
        }
        setAdoptError(friendlyError(caught, t) || t("启动入库失败"));
      } finally {
        setAdoptStarting(false);
      }
    },
    [libId, adoptEnrich, adoptResolve, adoptStarting],
  );

  const cancelAdopt = useCallback(async () => {
    // 乐观响应：先让按钮变成「正在中止…」并开始计时，再等后端确认。后端要等
    // 在途请求返回 + 当前批次落盘，这几秒里界面绝不能看起来没反应。
    setAdoptCancelPending(true);
    cancelRequestedAtRef.current = Date.now();
    try {
      const payload = await api.post<{ ok: boolean; cancelled: boolean; status?: AdoptStatus }>(
        "/api/libraries/adopt/cancel",
      );
      if (payload.status) setAdoptStatus(payload.status);
      if (!payload.cancelled) {
        setAdoptCancelPending(false);
        cancelRequestedAtRef.current = 0;
        onNotice(t("没有正在运行的入库任务"));
      }
    } catch (caught) {
      setAdoptCancelPending(false);
      cancelRequestedAtRef.current = 0;
      setAdoptError(caught instanceof Error ? caught.message : t("中止失败"));
    }
  }, [onNotice]);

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
    // 完成横幅描述的是上一个库的动作，换库即失效。
    setApplyResult(null);
    setApplyError("");
    // V3.6-W25：选择也必须跟着换库清空。保留上一个库的 work_id 会让「批量复制
    // 路径」复制出用户根本没在看的文献——那是比"选择被清掉"严重得多的错误。
    setPickedWorks(new Map());
    setPickedFiles(new Map());
    setMultiSelect(false);
    anchorWorkRef.current = null;
    anchorFileRef.current = null;
    setZoteroScope(null);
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

  /* V3.3 Wave 17 —— 只读：探测状态 + 当前库的批配表。没有 Zotero 就安静地跳过。 */
  useEffect(() => {
    let alive = true;
    if (!libId) {
      setZotero(null);
      setZoteroMatches({});
      return () => {
        alive = false;
      };
    }
    void (async () => {
      try {
        const status = await api.zoteroStatus();
        if (!alive) return;
        setZotero(status);
        if (!status.sqlite_exists && !status.running) {
          setZoteroMatches({});
          return;
        }
        const payload = await api.zoteroMatches(libId);
        if (alive) setZoteroMatches(payload.matches ?? {});
      } catch {
        // 探测失败只是"没有联动"，绝不该打断文献库本身。
        if (alive) setZoteroMatches({});
      }
    })();
    return () => {
      alive = false;
    };
  }, [libId]);

  const openInZotero = useCallback(
    async (match: ZoteroMatch) => {
      try {
        await api.zoteroOpen(match.select_uri);
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : t("打开失败"));
      }
    },
    [t],
  );

  const exportToZotero = useCallback(async () => {
    if (!libId) return;
    setZoteroBusy(true);
    setZoteroNote("");
    try {
      const payload = await api.zoteroExport({
        library_id: libId,
        // 有作用域就只导这些；没有就是整库（旧行为一字未改）。
        ...(zoteroScope?.length ? { work_ids: zoteroScope } : {}),
        format: zoteroFormat,
        incremental_only: zoteroIncremental,
      });
      setZoteroExported(payload);
      playSound("success");
      onNotice(
        t("已导出 {n} 篇，跳过 Zotero 已有的 {m} 篇", {
          n: payload.exported,
          m: payload.skipped_existing,
        }),
      );
    } catch (caught) {
      playSound("warn");
      setZoteroNote(
        caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("操作失败"),
      );
    } finally {
      setZoteroBusy(false);
    }
  }, [libId, onNotice, t, zoteroFormat, zoteroIncremental, zoteroScope]);

  const pushToZotero = useCallback(async () => {
    if (!libId) return;
    // 作用域优先：从「批量导入到 Zotero」进来时只推选中的那几篇；否则沿用
    // "当前筛选结果的前 50 篇"这条既有规则。
    const ids = zoteroScope?.length
      ? zoteroScope.slice(0, 50)
      : (data?.items ?? []).slice(0, 50).map((item) => item.work_id);
    if (!ids.length) return;
    setZoteroBusy(true);
    setZoteroNote("");
    try {
      const payload = await api.zoteroPush({ library_id: libId, work_ids: ids });
      playSound("success");
      onNotice(t("已推送 {n} 篇到 Zotero", { n: payload.pushed }));
    } catch (caught) {
      playSound("warn");
      setZoteroNote(
        caught instanceof ApiError ? `${caught.code} ${caught.message}` : t("操作失败"),
      );
    } finally {
      setZoteroBusy(false);
    }
  }, [data?.items, libId, onNotice, t, zoteroScope]);

  const makePlan = useCallback(
    async (kind: "dedup" | "organize") => {
      if (!libId) return;
      setPlanBusy(true);
      setPlanStep(t("正在扫描并生成{kind}计划（只读，不改动文件）…", { kind: t(KIND_LABEL[kind]) }));
      setError("");
      // 新计划让上一次的完成横幅失效：它描述的是另一批动作。
      setApplyResult(null);
      setApplyError("");
      setApplyTask(null);
      setPlanTask(null);
      setAborting(false);
      const settle = (payload: PlanPayload | null, why?: string) => {
        setPlanBusy(false);
        setPlanStep("");
        setPlanTask(null);
        if (!payload) {
          setPlan(null);
          if (why) setError(why);
          return;
        }
        setPlan(payload);
        setApplyOpen(false);
        setConfirmed(false);
        const skipped = payload.summary.skipped_unchanged ?? 0;
        onNotice(
          payload.summary.total
            ? t("{kind} · {n} 项", { kind: t(KIND_LABEL[kind]), n: payload.summary.total })
            : skipped > 0
              ? t("全部 {n} 个文件已按规范归位，无需移动", { n: skipped })
              : t("无动作"),
        );
      };
      try {
        // 走 /plan/start：规划要走完 15k 文件的目录树，同步接口会让页面
        // 在几分钟里既看不到进度、也没法中止。
        const start = await api.post<TaskStartPayload>(
          `/api/libraries/${encodeURIComponent(libId)}/plan/start`,
          { kind, recursive, strict_rename: strictRename },
        );
        setPlanTask(start.task);
        follow(start.task.task_id, (snapshot) => {
          if (!snapshot) return settle(null, t("生成计划失败"));
          if (snapshot.state === "error") {
            return settle(null, snapshot.message || t("生成计划失败"));
          }
          if (snapshot.state === "cancelled") {
            setPlan(null);
            setPlanBusy(false);
            setPlanStep("");
            onNotice(t("已中止生成计划"));
            return;
          }
          settle((snapshot.result ?? null) as PlanPayload | null, t("生成计划失败"));
        });
      } catch (caught) {
        settle(null, friendlyError(caught, t));
      }
    },
    [libId, recursive, strictRename, follow, onNotice, t],
  );

  const applyPlan = useCallback(async () => {
    if (!plan || !confirmed) return;
    setBusy(true);
    setPlanStep(t("正在执行{kind} · {n} 项…", {
      kind: t(KIND_LABEL[plan.kind] ?? plan.kind), n: plan.summary.total,
    }));
    setError("");
    setApplyError("");
    setAborting(false);
    const finishedKind = plan.kind;
    const skippedUnchanged = plan.summary.skipped_unchanged ?? 0;
    const expectedTotal = plan.summary.total;
    try {
      // ADR-0003 的两个门槛（plan_sha256 + 非空 confirm_summary）原样保留：
      // 异步化只改了"谁来等"，没有松掉任何一道人工闸门。
      const summary = t("{kind} · {n} 项 · {sha}", {
        kind: t(KIND_LABEL[plan.kind] ?? plan.kind),
        n: plan.summary.total,
        sha: sha12(plan.plan_sha256),
      });
      const start = await api.post<TaskStartPayload>(
        `/api/libraries/${encodeURIComponent(libId)}/apply/start`,
        { plan_sha256: plan.plan_sha256, confirm_summary: summary },
      );
      setApplyTask(start.task);
      follow(start.task.task_id, (snapshot) => {
        setBusy(false);
        setPlanStep("");
        if (!snapshot) {
          setApplyTask(null);
          setApplyError(t("执行失败：连接中断，请刷新后核对文件"));
          return;
        }
        if (snapshot.state === "error") {
          // 弹窗还开着，原因就显示在弹窗里（红条 + 进度条变红）。
          setApplyError(friendlyError(new ApiError(snapshot.error ?? "E_APPLY_FAILED",
            snapshot.message || t("执行失败"), 500), t));
          return;
        }
        const result = (snapshot.result ?? null) as ApplyResultPayload | null;
        const executed = result?.count ?? 0;
        const total = result?.total ?? expectedTotal;
        const remaining = result?.remaining ?? Math.max(0, total - executed);
        // 无论完成还是中止，审批已经核销、磁盘与数据库已经对齐，弹窗都必须关掉：
        // 那张动作表描述的是"计划时"的状态，再看下去只会误导。
        setPlan(null);
        setApplyOpen(false);
        setConfirmed(false);
        setApplyTask(null);
        setApplyResult({
          kind: finishedKind,
          count: executed,
          skippedUnchanged,
          total,
          cancelled: snapshot.state === "cancelled",
          remaining,
        });
        onNotice(
          snapshot.state === "cancelled"
            ? t("已中止 · 已完成 {done} / {total} 项", { done: executed, total })
            : t("{kind}动作已完成 · 共执行 {n} 项", {
                kind: t(KIND_LABEL[finishedKind] ?? finishedKind), n: executed,
              }),
        );
        void loadWorks();
        if (mode === "browse") void loadBrowse();
        onChanged();
      });
    } catch (caught) {
      const message = friendlyError(caught, t);
      setApplyError(message);
      setError(message);
      setBusy(false);
      setPlanStep("");
    }
  }, [
    plan, confirmed, libId, follow, loadWorks, loadBrowse, mode, onChanged, onNotice, t,
  ]);

  const rootPath =
    data?.library.root_path ||
    browse?.root_path ||
    libraries.find((item) => item.id === libId)?.root_path ||
    "";

  const adoptRunning = Boolean(adoptStatus?.running);
  /* V3.4.1：`running && (乐观本地 || 后端 cancelling)`。真正的「已中止」只有
     `!running && cancelled` —— 一个还在收尾的任务不许冒充"已经停下"。 */
  const adoptCancelling = Boolean(
    adoptRunning && (adoptCancelPending || adoptStatus?.cancelling),
  );
  // V3.1-W12：百分比、ETA、当前文件都由服务端派生。前端再算一次的结果必然
  // 与进度条不一致，而 walk 阶段（total 尚为 0）前端只能算出 0%——就是那个
  // 让人以为死机的「0/0」。
  const adoptPercent = adoptStatus?.percent ?? null;
  // 取消中不显示「预计剩余」：一个正在退出的任务没有"剩余"，只有"还要等几秒"。
  const adoptEta = adoptCancelling ? null : adoptStatus?.eta_ms ?? null;
  const adoptCancelSecs = adoptCancelling
    ? Math.max(
        Math.floor(cancelWaitMs / 1000),
        Math.floor((adoptStatus?.cancel_elapsed_ms ?? 0) / 1000),
      )
    : 0;
  const adoptCurrent = adoptStatus?.current_item ?? "";
  const adoptReportName = adoptStatus?.report_path
    ? adoptStatus.report_path.split(/[\\/]/).pop() ?? adoptStatus.report_path
    : "";

  const fullPath = useCallback(
    (relPath: string) => {
      if (!rootPath) return relPath;
      if (!relPath) return rootPath;
      const sep = rootPath.includes("\\") ? "\\" : "/";
      return `${rootPath.replace(/[\\/]+$/, "")}${sep}${relPath.replace(/[\\/]+/g, sep)}`;
    },
    [rootPath],
  );

  /* ------------------------------------------------ V3.6-W25 多选与批量 ---- */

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

  /** 复制路径：只复制真实存在的绝对路径，并把"跳过了几条"如实说出来。 */
  const copySelectedPaths = useCallback(async () => {
    const source = mode === "works" ? pickedWorkList : pickedFileList;
    const paths = source.map((item) => String(item.abs_path ?? "").trim()).filter(Boolean);
    const skipped = source.length - paths.length;
    if (!paths.length) {
      onNotice(t("选中的条目都没有本地 PDF 路径，没有可复制的路径"));
      return;
    }
    const ok = await copyText(paths.join("\n"));
    if (!ok) {
      playSound("warn");
      onNotice(t("复制失败：剪贴板不可用"));
      return;
    }
    playSound("tap");
    onNotice(
      skipped
        ? t("已复制 {n} 条路径，{m} 条没有本地 PDF 已跳过", { n: paths.length, m: skipped })
        : t("已复制 {n} 条路径", { n: paths.length }),
    );
  }, [mode, onNotice, pickedFileList, pickedWorkList, t]);

  /** 复制 DOI：去重、丢掉空值，一行一个。 */
  const copySelectedDois = useCallback(async () => {
    const seen = new Set<string>();
    pickedWorkList.forEach((item) => {
      const doi = String(item.doi ?? "").trim();
      if (doi) seen.add(doi);
    });
    const dois = Array.from(seen);
    if (!dois.length) {
      onNotice(t("选中的文献都没有 DOI（中文文献常用 CSTR / CNKI 标识）"));
      return;
    }
    const ok = await copyText(dois.join("\n"));
    playSound(ok ? "tap" : "warn");
    onNotice(
      ok ? t("已复制 {n} 条 DOI", { n: dois.length }) : t("复制失败：剪贴板不可用"),
    );
  }, [onNotice, pickedWorkList, t]);

  /**
   * 送去「发现与导入」批量解析。
   *
   * 三件事必须同时成立才算交接成功：去重后的路径非空、条数不超过
   * `MAX_BATCH_FILES`、App 真的切到了发现页。所以"0 条"与"超过上限"都在这里
   * 明确说出来，而不是安静地跳过去让用户以为点了没反应。
   */
  const sendSelectedToDiscover = useCallback(() => {
    const source = mode === "works" ? pickedWorkList : pickedFileList;
    const seen = new Set<string>();
    source.forEach((item) => {
      const path = String(item.abs_path ?? "").trim();
      if (path) seen.add(path);
    });
    const paths = Array.from(seen);
    if (!paths.length) {
      onNotice(t("选中的文献都没有本地 PDF，无法送去解析"));
      return;
    }
    if (paths.length > MAX_BATCH_FILES) {
      const trimmed = paths.slice(0, MAX_BATCH_FILES);
      onSendToDiscover(trimmed);
      playSound("tap");
      onNotice(
        t("最多一次送入 {n} 个 PDF，已送入前 {n} 个（共 {m} 个）", {
          n: MAX_BATCH_FILES,
          m: paths.length,
        }),
      );
      return;
    }
    onSendToDiscover(paths);
    playSound("tap");
    onNotice(t("已送去「发现与导入」{n} 个 PDF", { n: paths.length }));
  }, [mode, onNotice, onSendToDiscover, pickedFileList, pickedWorkList, t]);

  /** 批量导入 Zotero：打开既有面板，并把作用域预置为选中的 work_id。 */
  const openZoteroForSelection = useCallback(() => {
    const ids = pickedWorkList.map((item) => item.work_id);
    if (!ids.length) {
      onNotice(t("请先在「已入库」里选择文献"));
      return;
    }
    setZoteroScope(ids);
    setZoteroNote("");
    setZoteroPanel(true);
  }, [onNotice, pickedWorkList, t]);

  /** 批量动作清单：工具条与右键菜单共用同一份，避免两处文案/顺序漂移。 */
  const batchMenu = useCallback(
    (): MenuItem[] => {
      const items: MenuItem[] = [
        {
          id: "copy-paths",
          label: t("批量复制路径"),
          icon: <Copy size={13} />,
          onSelect: () => void copySelectedPaths(),
        },
        {
          id: "to-discover",
          label: t("送去「发现与导入」批量解析"),
          icon: <Search size={13} />,
          onSelect: () => sendSelectedToDiscover(),
        },
      ];
      if (mode === "works") {
        items.push({
          id: "copy-dois",
          label: t("批量复制 DOI"),
          icon: <Hash size={13} />,
          onSelect: () => void copySelectedDois(),
        });
      items.push({
        id: "to-zotero",
        label: t("批量导入到 Zotero"),
        icon: <Zap size={13} />,
        separatorBefore: true,
        onSelect: () => openZoteroForSelection(),
      });
      /* V4.3.2-W47B：仅在已入库视图提供；`mode === "browse"` 下选的是文件不是文献。 */
      items.push({
        id: "remove-from-library",
        label: t("从库移除记录"),
        icon: <Unlink size={13} />,
        separatorBefore: true,
        onSelect: () => openRemoveWorksModal(pickedWorkList.map((work) => work.work_id)),
      });
    }
    items.push({
      id: "clear",
      label: t("清空已选"),
      icon: <X size={13} />,
      separatorBefore: true,
      onSelect: () => clearSelection(),
    });
    return items;
    },
    [
      clearSelection, copySelectedDois, copySelectedPaths, mode,
      openRemoveWorksModal, openZoteroForSelection, pickedWorkList,
      sendSelectedToDiscover, t,
    ],
  );

  /**
   * 「管理 ▾」的全部条目。
   *
   * 这一页原来的九个按钮里，只有「刷新」与「多选」是一天点几次的；剩下七个
   * 一年点几次。按披露预算（Tier-2）它们必须收起来——但**一个都不许删**：
   * 登记库、扫描入库、打开目录、导入 Zotero、删除库（取消登记）都在这里，顺序按
   * "建设性 → 破坏性"排，删除库前后各有分隔线。
   *
   * V4.0.1（Wave 28）：三个布局预设**搬走了**——它们搬进顶栏那个四页共用的
   * 「⊞ 布局」。放在弹层里等于没有：用户的原话是"另外两页的布局按钮被删了"。
   */
  const manageItems: PopoverEntry[] = [
    {
      id: "register",
      label: t("登记库"),
      icon: <Plus size={13} />,
      checked: register,
      onSelect: () => setRegister((current) => !current),
    },
    {
      id: "adopt",
      label: t("扫描入库"),
      icon: <ScanLine size={13} />,
      checked: adoptOpen,
      disabled: !libId,
      onSelect: () => setAdoptOpen((current) => !current),
    },
    {
      id: "open-dir",
      label: t("打开目录"),
      icon: <FolderTree size={13} />,
      disabled: !libId,
      onSelect: () => void openDir(mode === "browse" ? browsePath : ""),
    },
    {
      id: "zotero",
      label: t("导入到 Zotero"),
      icon: <Zap size={13} />,
      checked: zoteroPanel,
      disabled: !libId,
      // 从命令条打开＝整库。批量入口（右键/批量条）会自己把作用域设好。
      onSelect: () => {
        setZoteroScope(null);
        setZoteroPanel((current) => !current);
      },
    },
    { id: "sep-destructive", divider: true },
    {
      id: "remove",
      label: t("删除库（取消登记）"),
      icon: <Trash2 size={13} />,
      danger: true,
      disabled: !libId,
      onSelect: () => {
        setRemoveError("");
        setRemoveOpen(true);
      },
    },
  ];

  /**
   * 批量操作栏。两个视图共用同一份 DOM，所以「已选 N 项」这个数字在哪一屏都
   * 指的是当前视图的选择——不存在"我在目录页却复制的文献库路径"。
   *
   * 门槛：`selectedCount >= 2`，或复选框模式下 `>= 1`（用户已经明确进入多选
   * 意图，一条也该给动作）。
   */
  const batchBar = batchOpen ? (
    <div className="batch-bar" role="region" aria-label={t("批量操作")}>
      <span className="batch-count">{t("已选 {n} 项", { n: selectedCount })}</span>
      <div className="batch-actions">
        <button
          className="btn tiny"
          title={t("复制所选 PDF 的绝对路径，一行一个")}
          onClick={() => void copySelectedPaths()}
        >
          <Copy size={12} /> {t("批量复制路径")}
        </button>
        <button
          className="btn tiny"
          title={t("把所选 PDF 交给「发现与导入」批量解析（一次最多 {n} 个）", {
            n: MAX_BATCH_FILES,
          })}
          onClick={() => sendSelectedToDiscover()}
        >
          <Search size={12} /> {t("送去「发现与导入」批量解析")}
        </button>
        {mode === "works" ? (
          <>
            <button
              className="btn tiny"
              title={t("复制所选文献的 DOI，去重后一行一个")}
              onClick={() => void copySelectedDois()}
            >
              <Hash size={12} /> {t("批量复制 DOI")}
            </button>
            <button
              className="btn tiny"
              title={t("只导出/直推所选的 {n} 篇到 Zotero", { n: selectedCount })}
              onClick={() => openZoteroForSelection()}
            >
              <Zap size={12} /> {t("批量导入到 Zotero")}
            </button>
            {/* V4.3.1-W43B：迁错库的事后补救。走 ADR-0003——先看计划，再审批执行。 */}
            <button
              className="btn tiny"
              disabled={!migrateKeys.length}
              title={
                migrateKeys.length
                  ? t("把所选的 {n} 篇文献迁到另一个文献库（先预览计划，确认后再执行）", {
                      n: migrateKeys.length,
                    })
                  : t("所选文献没有可用于迁移的标识（DOI 或指纹）")
              }
              onClick={() => setMigrateOpen(true)}
            >
              <FolderTree size={12} /> {t("迁移到其他库")}
            </button>
            {/* V4.3.2-W47B：只摘索引，不删磁盘文件——图标用 Unlink 而不是 Trash。 */}
            <button
              className="btn tiny"
              title={t("把所选的 {n} 篇文献从当前库移除（仅删数据库索引，不删磁盘 PDF）", {
                n: selectedCount,
              })}
              onClick={() => openRemoveWorksModal(pickedWorkList.map((work) => work.work_id))}
            >
              <Unlink size={12} /> {t("从库移除记录")}
            </button>
          </>
        ) : null}
      </div>
      <span className="spacer" />
      <button className="btn tiny subtle" onClick={() => clearSelection()}>
        <X size={12} /> {t("清空已选")}
      </button>
    </div>
  ) : null;

  /* V4.3-W33B：「多选 / 全选本页」搬进两张列表卡的 `.card-head`。
   *
   * 原来它们住在顶部命令条——但它们的作用域是**这一张表**，不是整页。放在
   * 命令条里，用户要先在顶上找开关，再回到下面的表里看效果；放在卡片头上，
   * 控件与它控制的东西在同一个视觉组里。两个视图共用同一份 JSX，语义完全一致。 */
  const multiSelectControls = (
    <>
      <button
        className={`cmd-trigger${multiSelect ? " is-open" : ""}`}
        title={
          multiSelect
            ? t("退出多选并清空已选")
            : t("多选：显示勾选框，可批量复制路径 / 送去解析 / 导入 Zotero")
        }
        onClick={() => {
          if (multiSelect) exitMultiSelect();
          else {
            playSound("toggle");
            setMultiSelect(true);
          }
        }}
      >
        {multiSelect ? t("退出多选") : t("多选")}
      </button>
      {multiSelect ? (
        <button
          className="cmd-trigger"
          disabled={mode === "works" ? !pageWorkIds.length : !(browse?.files ?? []).length}
          title={t("只勾选当前这一页可见的行")}
          onClick={() => (mode === "works" ? togglePageWorks() : togglePageFiles())}
        >
          {mode === "works"
            ? allPageSelected
              ? t("取消全选本页")
              : t("全选本页")
            : allFilesSelected
              ? t("取消全选本页")
              : t("全选本页")}
        </button>
      ) : null}
    </>
  );

  /** 空状态里的按钮：把登记表单打开并直接聚焦到名称，少点一次。 */
  const focusRegister = () => {
    setRegister(true);
    window.setTimeout(() => regNameRef.current?.focus(), 60);
  };

  const copy = useCallback(
    async (value: string | null | undefined, label: string) => {
      const ok = await copyText(String(value ?? ""));
      if (ok) onNotice(t("已复制 {item}", { item: t(label) }));
      else setError(t("复制失败：剪贴板不可用"));
    },
    [onNotice, t],
  );

  const workMenu = useCallback(
    (work: LibraryWork, file?: LibraryWorkFile): MenuItem[] => {
      const target = file ?? work.files.find((item) => item.exists) ?? work.files[0] ?? null;
      return [
        {
          id: "open",
          label: t("打开 PDF"),
          icon: <FileText size={13} />,
          disabled: !target?.exists,
          onSelect: () => {
            if (target?.exists) void openFile(target.rel_path);
          },
        },
        {
          id: "folder",
          label: t("打开所在文件夹"),
          icon: <FolderOpen size={13} />,
          disabled: !target,
          onSelect: () => {
            if (target) void openDir(dirname(target.rel_path));
          },
        },
        {
          id: "path",
          label: t("复制完整路径"),
          icon: <Copy size={13} />,
          disabled: !target,
          onSelect: () => void copy(fullPath(target?.rel_path ?? ""), t("完整路径")),
        },
        {
          id: "doi",
          label: t("复制 DOI"),
          icon: <Hash size={13} />,
          separatorBefore: true,
          disabled: !work.doi,
          onSelect: () => void copy(work.doi, " DOI"),
        },
        {
          id: "title",
          label: t("复制标题"),
          icon: <Type size={13} />,
          disabled: !work.title,
          onSelect: () => void copy(work.title, t("标题")),
        },
        /* V4.3.2-W47B：单行移除入口。只摘索引，磁盘 PDF 原样留在原处。 */
        {
          id: "remove-from-library",
          label: t("从库移除记录"),
          icon: <Unlink size={13} />,
          separatorBefore: true,
          onSelect: () => openRemoveWorksModal([work.work_id]),
        },
      ];
    },
    [copy, fullPath, openDir, openFile, openRemoveWorksModal],
  );

  const dirMenu = useCallback(
    (name: string, relPath: string): MenuItem[] => [
      {
        id: "enter",
        label: t("进入文件夹"),
        icon: <ChevronRight size={13} />,
        onSelect: () => setBrowsePath(relPath),
      },
      {
        id: "reveal",
        label: t("在资源管理器打开"),
        icon: <FolderOpen size={13} />,
        onSelect: () => void openDir(relPath),
      },
      {
        id: "path",
        label: t("复制完整路径"),
        icon: <Copy size={13} />,
        separatorBefore: true,
        onSelect: () => void copy(fullPath(relPath), t("完整路径")),
      },
      {
        id: "name",
        label: t("复制文件夹名"),
        icon: <Type size={13} />,
        onSelect: () => void copy(name, t("文件夹名")),
      },
    ],
    [copy, fullPath, openDir],
  );

  const browseFileMenu = useCallback(
    (name: string, relPath: string): MenuItem[] => [
      {
        id: "open",
        label: t("打开 PDF"),
        icon: <FileText size={13} />,
        onSelect: () => void openFile(relPath),
      },
      {
        id: "reveal",
        label: t("在资源管理器打开所在文件夹"),
        icon: <FolderOpen size={13} />,
        onSelect: () => void openDir(dirname(relPath)),
      },
      {
        id: "path",
        label: t("复制完整路径"),
        icon: <Copy size={13} />,
        separatorBefore: true,
        onSelect: () => void copy(fullPath(relPath), t("完整路径")),
      },
      {
        id: "name",
        label: t("复制文件名"),
        icon: <Type size={13} />,
        onSelect: () => void copy(name, t("文件名")),
      },
    ],
    [copy, fullPath, openDir, openFile],
  );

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
      <div className="card tight">
        {/* 单行命令条（Tier-1）：库选择 + 一句统计 + 视图分段 + 搜索 + 多选 + 管理 ▾。
            原来这里是 9 个平铺按钮 + 3 个徽章，一行装不下就换行，光工具栏吃掉
            两行半；低频动作（登记 / 扫描 / 打开目录 / Zotero / 删除库 / 布局）
            全部下沉到「管理 ▾」。 */}
        <div className="cmd-bar">
          <select
            className="input select"
            value={libId}
            onChange={(event) => {
              setLibId(event.target.value);
              setOffset(0); // page 1 of the newly selected library
              setPlan(null);
              setBrowsePath("");
              setBrowse(null);
            }}
            title={t("选择库")}
          >
            {libraries.length === 0 ? <option value="">{t("未登记")}</option> : null}
            {libraries.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name}
              </option>
            ))}
          </select>
          <span className="stat-inline">
            <b>{libraries.length}</b> {t("库")} · <b>{data?.counts.works ?? 0}</b>{" "}
            {t("文献")} · <b>{data?.counts.files ?? 0}</b> {t("文件")}
          </span>
          {data?.counts.missing ? (
            <span className="stat-inline is-dotted is-warn">
              <span className="dot warn" aria-hidden />
              <b>{data.counts.missing}</b> {t("缺文件")}
            </span>
          ) : null}
          <div className="seg-control" role="tablist" aria-label={t("浏览方式")}>
            <button
              role="tab"
              aria-selected={mode === "works"}
              className={mode === "works" ? "is-active" : ""}
              title={t("按已入库文献浏览")}
              onClick={() => {
                if (mode !== "works") playSound("tap");
                setMode("works");
              }}
            >
              {t("已入库")}
            </button>
            <button
              role="tab"
              aria-selected={mode === "browse"}
              className={mode === "browse" ? "is-active" : ""}
              title={t("按磁盘目录逐层浏览")}
              onClick={() => {
                if (mode !== "browse") playSound("tap");
                setMode("browse");
              }}
            >
              {t("目录浏览")}
            </button>
          </div>
          {mode === "works" ? (
            <label className="search">
              <Search size={13} />
              <input
                className="input bare"
                placeholder={t("DOI / 标题 / 作者")}
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
          ) : null}
          <span className="spacer" />
          {error ? (
            <span className="cmd-meta is-warn ellip" title={error}>{error}</span>
          ) : null}
          {/* Tier-2：六个低频动作 + 三个布局预设收进一个弹层。破坏性动作
              （删除库）单独分隔并标红，它只取消登记，硬盘上的 PDF 一个字节都不动。 */}
          <PopoverMenu
            label={t("管理")}
            trigger={<><Settings2 size={13} /> {t("管理")}</>}
            active={Boolean(register || adoptOpen || zoteroPanel)}
            items={manageItems}
            width={250}
            align="end"
          />
          <button
            className="icon-btn"
            title={t("刷新")}
            onClick={() => void (mode === "browse" ? loadBrowse() : loadWorks())}
            disabled={busy || browseBusy}
          >
            <RefreshCw size={15} />
          </button>
        </div>
        {zoteroPanel ? (
          <div className="card tight">
            <div className="toolbar">
              <span className="badge accent">Zotero</span>
              <span className="hint-inline">
                {zotero?.installed
                  ? `${t("已安装")} ${zotero.version || ""}`.trim()
                  : t("未检测到 Zotero")}
                {zotero?.running ? ` · ${t("运行中")}` : ` · ${t("未运行")}`}
              </span>
              <span className="spacer" />
              <button
                className="icon-btn"
                title={t("关闭")}
                onClick={() => setZoteroPanel(false)}
              >
                <X size={14} />
              </button>
            </div>
            <p className="field-hint">
              {t("在 Zotero 里用「文件 → 导入」选择这个文件；导入时选「链接到原始位置」，不要复制一份 PDF")}
            </p>
            <div className="toolbar">
              <div className="seg">
                <button
                  className={`seg-item${zoteroFormat === "bib" ? " is-active" : ""}`}
                  onClick={() => setZoteroFormat("bib")}
                >
                  {t("导出 BibLaTeX (.bib)")}
                </button>
                <button
                  className={`seg-item${zoteroFormat === "ris" ? " is-active" : ""}`}
                  onClick={() => setZoteroFormat("ris")}
                >
                  {t("导出 RIS (.ris)")}
                </button>
              </div>
              <label className="hint-inline">
                <input
                  type="checkbox"
                  checked={zoteroIncremental}
                  onChange={(event) => setZoteroIncremental(event.target.checked)}
                />{" "}
                {t("仅导出 Zotero 尚无的新文献")}
              </label>
              <span className="spacer" />
              <button
                className="btn"
                disabled={!libId || zoteroBusy}
                onClick={() => void exportToZotero()}
              >
                <FileText size={13} /> {t("导出文件")}
              </button>
            </div>
            {zoteroExported ? (
              <div className="toolbar">
                <span className="badge ok">
                  {t("已导出 {n} 篇，跳过 Zotero 已有的 {m} 篇", {
                    n: zoteroExported.exported,
                    m: zoteroExported.skipped_existing,
                  })}
                </span>
                <span className="mono ellip" title={zoteroExported.output_path}>
                  {zoteroExported.output_path}
                </span>
                <span className="spacer" />
                <button
                  className="btn tiny"
                  onClick={() => void copy(zoteroExported.output_path, t("文件位置"))}
                >
                  <Copy size={12} /> {t("复制路径")}
                </button>
                <button
                  className="btn tiny"
                  onClick={() => void openDir("")}
                >
                  <FolderOpen size={12} /> {t("打开所在目录")}
                </button>
              </div>
            ) : null}
            <div className="toolbar">
              <span className="hint-inline">{t("小批量实时直推")}</span>
              <span className="hint-inline">
                · {t("实时直推一次最多 50 篇；更多请用上面的导出文件")}
              </span>
              {/* V3.6-W25：作用域可见、可撤销。不写这一条的话，"为什么只导出了 3
                  篇"会变成一个无从解释的现象。 */}
              {zoteroScope?.length ? (
                <>
                  <span className="badge accent">
                    {t("仅已选 {n} 篇", { n: zoteroScope.length })}
                  </span>
                  <button
                    className="btn tiny subtle"
                    onClick={() => setZoteroScope(null)}
                    title={t("改为整库导出/直推")}
                  >
                    {t("改为整库")}
                  </button>
                </>
              ) : (
                <span className="badge">{t("整库")}</span>
              )}
              <span className="spacer" />
              <button
                className="btn"
                disabled={
                  !zotero?.running
                  || zoteroBusy
                  || !(zoteroScope?.length || (data?.items ?? []).length)
                }
                title={
                  zotero?.running
                    ? zoteroScope?.length
                      ? t("只推送已选的 {n} 篇", { n: zoteroScope.length })
                      : t("推送当前筛选结果的前 50 篇")
                    : t("Zotero 没有运行，实时直推不可用")
                }
                onClick={() => void pushToZotero()}
              >
                <Zap size={13} />{" "}
                {t("直推 {n} 篇到 Zotero", {
                  n: Math.min(50, zoteroScope?.length || (data?.items ?? []).length),
                })}
              </button>
            </div>
            {zoteroNote ? <span className="badge warn">{zoteroNote}</span> : null}
          </div>
        ) : null}
        {libraries.length === 0 ? (
          <div className="onboard-strip">
            <Sparkles size={13} />
            <span>{t("还没有文献库：先建一个目标库，下载才会归档进去")}</span>
            <span className="spacer" />
            <button className="btn tiny" onClick={focusRegister}>
              {t("新建文献库")}
            </button>
            <button className="btn tiny subtle" onClick={() => onOpenHelp("quick-start")}>
              {t("查看快速上手")}
            </button>
          </div>
        ) : null}
        {register ? (
          <div className="toolbar">
            <input
              ref={regNameRef}
              className="input"
              placeholder={t("名称")}
              value={regName}
              onChange={(event) => setRegName(event.target.value)}
            />
            <input
              className="input wide"
              placeholder={t("本地路径")}
              value={regPath}
              spellCheck={false}
              onChange={(event) => setRegPath(event.target.value)}
            />
            <button
              className="btn subtle"
              disabled={picking}
              title={t("在系统对话框里选择库文件夹，自动填入路径与库名")}
              onClick={() => void pickFolder()}
            >
              <FolderSearch size={13} /> {picking ? t("选择中…") : t("选择文件夹…")}
            </button>
            <button className="btn primary" disabled={busy} onClick={() => void registerLibrary()}>
              {t("登记")}
            </button>
          </div>
        ) : null}
        {libId && probe?.has_unindexed && !adoptRunning ? (
          <div className="onboard-strip">
            <ScanLine size={13} />
            <span>{t("检测到目录中存在未入库 PDF，是否原地扫描入库？（只读不移动、不改名）")}</span>
            <span className="spacer" />
            <button
              className="btn tiny primary"
              disabled={adoptStarting}
              onClick={() => void startAdopt()}
            >
              {adoptStarting ? t("启动中…") : t("扫描入库")}
            </button>
          </div>
        ) : null}
        {adoptOpen && libId ? (
          <div className="adopt-panel">
            <div className="toolbar">
              <label className="toggle" title={t("用 OpenAlex 批量补齐期刊、卷期、页码与作者")}>
                <input
                  type="checkbox"
                  checked={adoptEnrich}
                  disabled={adoptRunning || adoptStarting}
                  onChange={(event) => setAdoptEnrich(event.target.checked)}
                />
                {t("扫完后批量补齐 DOI 书目（OpenAlex 50 条/批）")}
              </label>
              <label className="toggle" title={t("只接受标题、年份、作者同时命中的高置信结果")}>
                <input
                  type="checkbox"
                  checked={adoptResolve}
                  disabled={adoptRunning || adoptStarting}
                  onChange={(event) => setAdoptResolve(event.target.checked)}
                />
                {t("高置信反查缺失 DOI")}
              </label>
              <span className="spacer" />
              <button
                className="btn primary"
                disabled={adoptRunning || adoptStarting}
                onClick={() => void startAdopt(false)}
              >
                <ScanLine size={13} />{' '}
                {adoptStarting ? t("启动中…") : t("本地快扫入库（增量）")}
              </button>
              <button
                className="btn"
                disabled={adoptRunning || adoptStarting}
                onClick={() => void startAdopt(true)}
              >
                {t("仅补全已有条目")}
              </button>
              {adoptRunning ? (
                <button
                  className={`btn${adoptCancelling ? " is-cancelling" : ""}`}
                  disabled={adoptCancelling}
                  aria-busy={adoptCancelling}
                  onClick={() => void cancelAdopt()}
                >
                  {adoptCancelling ? (
                    <>
                      <span className="adopt-spinner" aria-hidden="true" />
                      {t("正在中止…")}
                    </>
                  ) : (
                    t("中止")
                  )}
                </button>
              ) : null}
            </div>
            {adoptError ? <p className="hint-inline err">{adoptError}</p> : null}
            {adoptStatus && (adoptRunning || adoptStatus.finished_at) ? (
              <>
                <div className="toolbar adopt-stats">
                  <span className="badge accent">
                    {t("阶段 {phase}", { phase: adoptPhaseLabel(adoptStatus.phase, t) })}
                  </span>
                  <span className="badge mono">
                    {adoptStatus.processed}/{adoptStatus.total}
                  </span>
                  <span className="badge ok">{t("新增 {n}", { n: adoptStatus.adopted })}</span>
                  <span className="badge">{t("跳过 {n}", { n: adoptStatus.skipped })}</span>
                  <span className="badge">
                    {t("含 DOI {n}", { n: adoptStatus.with_doi })}
                  </span>
                  <span className="badge">
                    {t("已补全 {n}", { n: adoptStatus.enriched })}
                  </span>
                  {adoptStatus.corrupt ? (
                    <span className="badge warn">
                      {t("异常 {n}", { n: adoptStatus.corrupt })}
                    </span>
                  ) : null}
                  {adoptStatus.cancelled && !adoptRunning ? (
                    <span className="badge warn">{t("已中止")}</span>
                  ) : null}
                  {adoptCancelling ? (
                    <span
                      className="badge warn adopt-cancelling-badge"
                      role="status"
                      aria-live="polite"
                    >
                      {t("正在中止…")}
                    </span>
                  ) : null}
                  {adoptStatus.openalex_quota_exhausted ? (
                    <span
                      className="badge warn"
                      title={openAlexSourceHint(adoptStatus.sources_used, t)}
                    >
                      {t("OpenAlex 额度已限流 · 免费源接力")}
                    </span>
                  ) : null}
                  <span className="spacer" />
                  {adoptRunning && !adoptCancelling ? (
                    <span className="hint-inline mono">
                      {t("已用 {elapsed}", { elapsed: formatDuration(adoptStatus.elapsed_ms) })}
                      {adoptEta !== null && adoptEta !== undefined
                        ? ` · ${t("预计剩余 {eta}", { eta: formatDuration(adoptEta) })}`
                        : ""}
                    </span>
                  ) : null}
                  {adoptCancelling ? (
                    <span
                      className="hint-inline adopt-cancel-hint"
                      role="status"
                      aria-live="polite"
                    >
                      {t(
                        "正在中止：等待当前网络请求/批次安全落盘后停止（已等待 {secs}s，已入库条目不会丢失）",
                        { secs: adoptCancelSecs },
                      )}
                    </span>
                  ) : null}
                </div>
                {/* percent 为 null 时画不确定波纹条——它必须与「停在 0%」不同。 */}
                <div
                  className={`progress task-bar-track${
                    adoptPercent === null && adoptRunning ? " is-indeterminate" : ""
                  }${adoptCancelling ? " is-cancelling" : ""}`}
                  title={adoptPercent === null ? t("计数中") : `${adoptPercent}%`}
                >
                  <div
                    className="progress-fill"
                    style={adoptPercent === null
                      ? { width: "38%" }
                      : { width: `${Math.max(0, Math.min(100, adoptPercent))}%` }}
                  />
                </div>
                {adoptRunning && adoptCurrent ? (
                  <p className="hint-inline mono ellip" title={adoptCurrent}>
                    {adoptCurrent}
                  </p>
                ) : null}
                {adoptStatus.error ? (
                  <p className="hint-inline err">{t("入库失败：{code}", { code: adoptStatus.error })}</p>
                ) : null}
                {!adoptRunning && adoptStatus.report_path ? (
                  <div className="toolbar">
                    <span className="hint-inline mono ellip" title={adoptStatus.report_path}>
                      {t("体检报告")}：{adoptReportName}
                    </span>
                    <span className="spacer" />
                    <button
                      className="icon-btn"
                      title={t("复制报告路径")}
                      onClick={() => void copy(adoptStatus.report_path, t("报告路径"))}
                    >
                      <Copy size={13} />
                    </button>
                  </div>
                ) : null}
              </>
            ) : (
              <p className="empty-note">{t("原地扫描：只读文件，只写数据库与体检报告")}</p>
            )}
          </div>
        ) : null}
      </div>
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
        <div className="card">
          <div className="card-head">
            <span className="card-title">{t("文献")}</span>
            <span className="badge">{data?.total ?? 0}</span>
            <span className="spacer" />
            {multiSelectControls}
            {planBusy ? <span className="hint-inline">{t("生成中")}</span> : null}
          </div>
          {batchBar}
          <div
            className={`table-wrap tall${brushKind === "works" ? " is-brush-selecting" : ""}`}
          >
            <table className="table">
              <thead>
                <tr>
                  {multiSelect ? (
                    <th className="c-check">
                      <input
                        type="checkbox"
                        className="row-check"
                        checked={allPageSelected}
                        ref={(node) => {
                          if (node) {
                            node.indeterminate = pickedWorkList.length > 0 && !allPageSelected;
                          }
                        }}
                        title={t("全选本页（当前 {n} 行）", { n: pageWorkIds.length })}
                        aria-label={t("全选本页（当前 {n} 行）", { n: pageWorkIds.length })}
                        onChange={togglePageWorks}
                      />
                    </th>
                  ) : null}
                  <th>DOI</th>
                  <th>{t("标题")}</th>
                  <th className="c-author">{t("作者")}</th>
                  <th className="c-year">{t("年")}</th>
                  <th className="c-files">{t("文件")}</th>
                  <th className="c-op" />
                </tr>
              </thead>
              <tbody>
                {(data?.items ?? []).map((item) => {
                  const present = item.files.filter((file) => file.exists).length;
                  const primary =
                    item.files.find((file) => file.exists) ?? item.files[0] ?? null;
                  const checked = pickedWorks.has(item.work_id);
                  return (
                    <tr
                      key={item.work_id}
                      className={`is-clickable${item.work_id === selectedId ? " is-selected" : ""}`}
                      onClick={(event) => handleWorkClick(event, item)}
                      onPointerEnter={() => brushEnter("works", item.work_id)}
                      onContextMenu={(event) => {
                        setSelectedId(item.work_id);
                        // 右键一条已在批量选择里的行 → 先给批量动作，再给单行动作。
                        // 两组之间必须有分隔线，否则"打开 PDF"看起来像是批量的第
                        // 五个动作，那是会出事的误读。
                        const single = workMenu(item);
                        const items =
                          batchOpen && checked
                            ? [...batchMenu(), ...single.map((entry, index) =>
                                index === 0 ? { ...entry, separatorBefore: true } : entry)]
                            : single;
                        openMenu(event, items, item.title ?? undefined);
                      }}
                      onDoubleClick={() => {
                        if (primary?.exists) void openFile(primary.rel_path);
                      }}
                    >
                      {multiSelect ? (
                        <td
                          className="c-check"
                          onPointerDown={(event) => {
                            if (event.button !== 0 || event.shiftKey) return;
                            beginBrush("works", item.work_id, checked);
                          }}
                        >
                          <input
                            type="checkbox"
                            className="row-check"
                            checked={checked}
                            aria-label={t("选中 {target}", { target: item.title ?? item.doi ?? item.work_id })}
                            title={t("选中这一条")}
                            onClick={(event) => handleWorkCheckClick(event, item)}
                            onChange={() => {}}
                            onKeyDown={(event) => {
                              if (event.key === " " || event.key === "Enter") {
                                event.preventDefault();
                                toggleWork(item);
                              }
                            }}
                          />
                        </td>
                      ) : null}
                      <td className="mono ellip" title={item.doi ?? ""}>
                        {item.doi ?? "—"}
                      </td>
                      <td className="ellip c-title" title={item.title ?? ""}>
                        {zoteroMatches[String(item.work_id)] ? (
                          <span
                            className="badge accent"
                            title={`Zotero ${zoteroMatches[String(item.work_id)].item_key}`}
                          >
                            Z
                          </span>
                        ) : null}{" "}
                        {item.title || "—"}
                      </td>
                      <td className="ellip c-author">{item.first_author_family || "—"}</td>
                      <td className="c-year">{item.year ?? ""}</td>
                      <td className="c-files">
                        <span className={`badge${present ? " ok" : " warn"}`}>
                          {present}/{item.files.length}
                        </span>
                      </td>
                      <td className="c-op">
                        <button
                          className="icon-btn"
                          title={t("更多操作")}
                          onClick={(event) => {
                            event.stopPropagation();
                            openMenu(event, workMenu(item), item.title ?? undefined);
                          }}
                        >
                          <Ellipsis size={14} />
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {libId && (data?.items.length ?? 0) === 0 ? (
              busy ? (
                /* V4.1-W29：读取中不再是三个字，而是一叠与真实行同高的骨架条——
                   它说的是"马上会有一张表"，而不是"这里没有东西"。 */
                <div className="skeleton-list" aria-busy="true" aria-live="polite">
                  <span className="skeleton-row" />
                  <span className="skeleton-row" />
                  <span className="skeleton-row is-short" />
                  <span className="skeleton-row" />
                  <span className="skeleton-row is-short" />
                </div>
              ) : (
                <EmptyState
                  icon={<Search size={18} />}
                  title={t("无匹配文献")}
                  hint={t("换一个搜索词，或放宽筛选条件再试")}
                />
              )
            ) : null}
            {!libId ? (
              <EmptyState
                icon={<FolderOpen size={18} />}
                title={t("先登记一个库")}
                hint={t("在「管理 ▾」里登记一个文献库，文献表会出现在这里")}
              />
            ) : null}
          </div>
          {libId && totalWorks > 0 ? (
            <div className="pager">
              <button
                type="button"
                className="btn subtle"
                disabled={busy || offset <= 0}
                onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}
              >
                {t("上一页")}
              </button>
              <span className="pager-status">
                {t("第 {page} / {pages} 页 · 共 {n} 篇", {
                  page: pageIndex, pages: pageCount, n: totalWorks,
                })}
              </span>
              <button
                type="button"
                className="btn subtle"
                disabled={busy || offset + PAGE_SIZE >= totalWorks}
                onClick={() => setOffset(offset + PAGE_SIZE)}
              >
                {t("下一页")}
              </button>
            </div>
          ) : null}
        </div>
                  ),
                },
                {
                  id: "detail",
                  title: t("文献详情"),
                  minW: 3,
                  minH: 2,
                  node: (
        <div className="card">
          <div className="card-head">
            <span className="card-title">{t("详情")}</span>
            <span className="spacer" />
            {selected?.files[0]?.exists ? (
              <button
                className="btn subtle"
                onClick={() => void openFile(selected.files[0].rel_path)}
              >
                <FolderOpen size={13} /> {t("打开 PDF")}
              </button>
            ) : null}
          </div>
          {selected ? (
            <>
              <dl className="detail">
                <dt>{t("标题")}</dt>
                <dd>{selected.title || "—"}</dd>
                <dt>{t("作者")}</dt>
                <dd>{selected.authors.length ? selected.authors.join(", ") : "—"}</dd>
                <dt>{t("年份")}</dt>
                <dd className="mono">{selected.year ?? "—"}</dd>
                <dt>{t("期刊")}</dt>
                <dd>{selected.journal || "—"}</dd>
                <dt>DOI</dt>
                <dd className="mono">{selected.doi ?? "—"}</dd>
                {selectedExternalIds.length ? (
                  <>
                    <dt>{t("标识")}</dt>
                    <dd className="id-badges">
                      {selectedExternalIds.map(([key, value]) => (
                        <span key={key} className="badge id-badge" title={`${key} ${value}`}>
                          <span className="id-badge-key">
                            {t(EXTERNAL_ID_LABELS[key] ?? key)}
                          </span>
                          <span className="mono id-badge-value">{value}</span>
                        </span>
                      ))}
                    </dd>
                  </>
                ) : null}
                {zoteroMatches[String(selected.work_id)] ? (
                  <>
                    <dt>Zotero</dt>
                    <dd>
                      <span className="mono">
                        {zoteroMatches[String(selected.work_id)].item_key}
                      </span>
                      <span className="spacer" />
                      <button
                        className="btn tiny"
                        onClick={() =>
                          void openInZotero(zoteroMatches[String(selected.work_id)])
                        }
                      >
                        <Zap size={12} /> {t("在 Zotero 中打开")}
                      </button>
                    </dd>
                  </>
                ) : null}
                <dt>{t("类型")}</dt>
                <dd>{selected.kind}</dd>
                {selected.language ? (
                  <>
                    <dt>{t("语言")}</dt>
                    <dd>{t(LANGUAGE_LABEL[selected.language] ?? selected.language)}</dd>
                  </>
                ) : null}
              </dl>
              {selected.abstract ? (
                <details className="abstract">
                  <summary>{t("摘要")}</summary>
                  <p>{selected.abstract}</p>
                </details>
              ) : null}
              <div className="files">
                {selected.files.map((file) => (
                  <div
                    key={file.file_id}
                    className="file-row is-clickable"
                    onContextMenu={(event) =>
                      openMenu(event, workMenu(selected, file), file.rel_path)
                    }
                    onDoubleClick={() => {
                      if (file.exists) void openFile(file.rel_path);
                    }}
                  >
                    <span className={`dot ${file.exists ? "ok" : "err"}`} />
                    <span className="mono ellip" title={file.rel_path}>
                      {file.rel_path}
                    </span>
                    <span className="spacer" />
                    <span className="badge">{file.validation_status}</span>
                    {file.is_primary ? <span className="badge accent">{t("主")}</span> : null}
                    <button
                      className="icon-btn"
                      title={t("更多操作")}
                      onClick={(event) => openMenu(event, workMenu(selected, file), file.rel_path)}
                    >
                      <Ellipsis size={14} />
                    </button>
                  </div>
                ))}
              </div>
            </>
          ) : (
            <p className="empty-note">{t("选择一行")}</p>
          )}
        </div>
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
      <CollapsibleBar
        title={t("库维护")}
        icon={<ListChecks size={13} />}
        defaultOpen={false}
        summary={
          planBusy && planStep
            ? planStep
            : plan
              ? `${t(KIND_LABEL[plan.kind] ?? plan.kind)} · ${plan.summary.total} ${t("动作")}`
              : t("生成计划只读，不改动文件")
        }
        badge={plan?.review_required.length ? `${plan.review_required.length} ${t("需人工")}` : undefined}
        open={maintenanceOpen || Boolean(plan) || applyOpen}
        onOpenChange={setMaintenanceOpen}
      >
      <div className="card">
        <div className="toolbar">
          <label className="toggle" title={t("整理时包含子目录")}>
            <input
              type="checkbox"
              checked={recursive}
              onChange={(event) => setRecursive(event.target.checked)}
            />
            {t("递归")}
          </label>
          <span className="spacer" />
          <button
            className="btn"
            disabled={!libId || planBusy}
            onClick={() => void makePlan("dedup")}
          >
            <Trash2 size={13} /> {t("去重计划")}
          </button>
          <button
            className="btn"
            disabled={!libId || planBusy}
            onClick={() => void makePlan("organize")}
          >
            <ListChecks size={13} /> {t("整理计划")}
          </button>
        </div>

        {/* V3.1-W12 保守模式开关。默认不勾：已经在规范路径上的文件不该因为
            一个连接符的差别被反复改名，那既产生无意义的 MOVE，也让 apply 的
            1,248 次 fsync 白烧。勾上就退回 Wave 11 之前的严格模板重命名。 */}
        <div className="toolbar plan-options">
          <label
            className="toggle"
            title={t(
              "默认只在文件丢失规范结构、或文件名与书目严重不符时才整理；勾选后按模板重命名所有已归位文件（会产生大量无意义的移动）",
            )}
          >
            <input
              type="checkbox"
              checked={strictRename}
              disabled={!libId || planBusy}
              onChange={(event) => setStrictRename(event.target.checked)}
            />
            {t("严格规范重命名已归位文件")}
          </label>
          <span className="hint-inline">
            {strictRename
              ? t("严格模式：已归位的文件也会按模板重命名")
              : t("保守模式：只整理缺失结构或元数据冲突的文件")}
          </span>
        </div>

        {planTask ? (
          <TaskProgressBar
            task={planTask}
            aborting={aborting}
            onAbort={() => void abortTask(planTask.task_id)}
          />
        ) : planStep && !applyOpen ? (
          <ActivityBar label={planStep} stepKey={planStep} />
        ) : null}

        {applyResult ? (
          <div className={`apply-done${applyResult.cancelled ? " is-cancelled" : ""}`}>
            <span>
              {applyResult.cancelled ? "⏹ " : "✓ "}
              {applyResult.cancelled
                ? t("已中止 · 已完成 {done} / {total} 项，剩余 {rest} 项未改动", {
                    done: applyResult.count,
                    total: applyResult.total ?? applyResult.count + (applyResult.remaining ?? 0),
                    rest: applyResult.remaining ?? 0,
                  })
                : t("{kind}动作已完成 · 共执行 {n} 项", {
                    kind: t(KIND_LABEL[applyResult.kind] ?? applyResult.kind),
                    n: applyResult.count,
                  })}
            </span>
            {applyResult.skippedUnchanged > 0 ? (
              <span className="badge ok">
                {t("已归位 {n}", { n: applyResult.skippedUnchanged })}
              </span>
            ) : null}
            <button
              className="icon-btn mini"
              title={t("关闭")}
              onClick={() => setApplyResult(null)}
            >
              <X size={12} />
            </button>
          </div>
        ) : null}

        {plan ? (
          <>
            <div className="toolbar">
              <span className="badge accent">{t(KIND_LABEL[plan.kind] ?? plan.kind)}</span>
              <span className="badge">{plan.summary.total} {t("动作")}</span>
              {(plan.summary.skipped_unchanged ?? 0) > 0 ? (
                <span className="badge ok">
                  {t("已归位 {n}", { n: plan.summary.skipped_unchanged })}
                </span>
              ) : null}
              <span className="badge mono" title={plan.plan_sha256}>
                {sha12(plan.plan_sha256)}
              </span>
              {plan.summary.bytes ? (
                <span className="badge">{(plan.summary.bytes / 1048576).toFixed(1)} MiB</span>
              ) : null}
              {plan.review_required.length ? (
                <span className="badge warn">{plan.review_required.length} {t("需人工")}</span>
              ) : null}
              <span className="spacer" />
              <button className="btn" onClick={() => setPlan(null)}>
                {t("放弃")}
              </button>
              <button
                className="btn primary"
                disabled={!plan.summary.total}
                onClick={() => {
                  setApplyError("");
                  setApplyOpen(true);
                }}
              >
                <FileSearch size={13} /> {t("审批并执行")}
              </button>
            </div>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th className="c-op">{t("动作")}</th>
                    <th>{t("源")}</th>
                    <th>{t("目标")}</th>
                  </tr>
                </thead>
                <tbody>
                  {plan.actions.map((action, index) => (
                    <tr key={`${action.source_path}-${index}`}>
                      <td className="c-op">
                        <span className={`badge${action.op_type === "DELETE" ? " warn" : ""}`}>
                          {action.op_type}
                        </span>
                      </td>
                      <td className="mono ellip" title={action.source_path}>
                        {action.source_path}
                      </td>
                      <td className="mono ellip" title={action.target_path ?? ""}>
                        {action.target_path ?? "—"}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {plan.actions.length === 0 ? <p className="empty-note">{t("无动作")}</p> : null}
            </div>
          </>
        ) : (
          <p className="empty-note">{t("生成计划只读，不改动文件")}</p>
        )}
      </div>
      </CollapsibleBar>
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
        <div className="card">
          <div className="card-head">
            <span className="card-title">{t("目录")}</span>
            <span className="spacer" />
            {multiSelectControls}
            {browseBusy ? <span className="hint-inline">{t("读取中")}</span> : null}
            <span className="badge">{browse?.dirs.length ?? 0} {t("文件夹")}</span>
            <span className="badge">{browse?.files.length ?? 0} PDF</span>
            <button
              className="icon-btn"
              title={t("在资源管理器打开当前目录")}
              disabled={!libId}
              onClick={() => void openDir(browsePath)}
            >
              <FolderOpen size={14} />
            </button>
          </div>

          <div className="crumbs">
            {(browse?.breadcrumbs ?? [{ name: t("库根"), rel_path: "" }]).map((crumb, index, all) => (
              <span key={crumb.rel_path || "root"} className="crumb-item">
                {index ? <ChevronRight size={12} className="crumb-sep" /> : null}
                <button
                  className={`crumb${index === all.length - 1 ? " is-current" : ""}`}
                  onClick={() => setBrowsePath(crumb.rel_path)}
                >
                  {crumb.name}
                </button>
              </span>
            ))}
          </div>

          {batchBar}
          <div
            ref={browseWrapRef}
            className={`table-wrap tall${brushKind === "browse" ? " is-brush-selecting" : ""}`}
          >
            <table className="table">
              <thead>
                <tr>
                  {multiSelect ? (
                    <th className="c-check">
                      <input
                        type="checkbox"
                        className="row-check"
                        checked={allFilesSelected}
                        ref={(node) => {
                          if (node) {
                            node.indeterminate = pickedFileList.length > 0 && !allFilesSelected;
                          }
                        }}
                        title={t("全选本页（当前 {n} 个 PDF）", {
                          n: (browse?.files ?? []).length,
                        })}
                        aria-label={t("全选本页（当前 {n} 个 PDF）", {
                          n: (browse?.files ?? []).length,
                        })}
                        onChange={togglePageFiles}
                      />
                    </th>
                  ) : null}
                  <th>{t("名称")}</th>
                  <th className="c-year">{t("类型")}</th>
                  <th className="c-files">{t("大小")}</th>
                  <th className="c-op" />
                </tr>
              </thead>
              <tbody>
                <VirtualRows
                  items={browseRows}
                  scrollContainerRef={browseWrapRef}
                  rowHeight={36}
                  colSpan={multiSelect ? 5 : 4}
                  renderRow={(row) => {
                    if (row.kind === "dir") {
                      const dir = row.dir;
                      return (
                        <tr
                          key={dir.rel_path}
                          className="is-clickable"
                          onClick={() => setBrowsePath(dir.rel_path)}
                          onContextMenu={(event) => openMenu(event, dirMenu(dir.name, dir.rel_path))}
                          onDoubleClick={() => void openDir(dir.rel_path)}
                        >
                          {multiSelect ? <td className="c-check" /> : null}
                          <td className="ellip" title={dir.rel_path}>
                            <FolderOpen size={13} className="row-icon" /> {dir.name}
                          </td>
                          <td className="c-year">{t("文件夹")}</td>
                          <td className="c-files">—</td>
                          <td className="c-op">
                            <button
                              className="icon-btn"
                              title={t("更多操作")}
                              onClick={(event) => {
                                event.stopPropagation();
                                openMenu(event, dirMenu(dir.name, dir.rel_path));
                              }}
                            >
                              <Ellipsis size={14} />
                            </button>
                          </td>
                        </tr>
                      );
                    }
                    const file = row.file;
                    const checked = pickedFiles.has(file.rel_path);
                    return (
                      <tr
                        key={file.rel_path}
                        className={`is-clickable${checked ? " is-selected" : ""}`}
                        onClick={(event) => handleFileClick(event, file)}
                        onPointerEnter={() => brushEnter("browse", file.rel_path)}
                        onContextMenu={(event) => {
                          const single = browseFileMenu(file.name, file.rel_path);
                          const items =
                            batchOpen && checked
                              ? [...batchMenu(), ...single.map((entry, index) =>
                                  index === 0 ? { ...entry, separatorBefore: true } : entry)]
                              : single;
                          openMenu(event, items, file.title ?? file.name);
                        }}
                        onDoubleClick={() => void openDir(dirname(file.rel_path))}
                      >
                        {multiSelect ? (
                          <td
                            className="c-check"
                            onPointerDown={(event) => {
                              if (event.button !== 0 || event.shiftKey) return;
                              beginBrush("browse", file.rel_path, checked);
                            }}
                          >
                            <input
                              type="checkbox"
                              className="row-check"
                              checked={checked}
                              aria-label={t("选中 {target}", { target: file.name })}
                              title={t("选中这一条")}
                              onClick={(event) => handleFileCheckClick(event, file)}
                              onChange={() => {}}
                              onKeyDown={(event) => {
                                if (event.key === " " || event.key === "Enter") {
                                  event.preventDefault();
                                  toggleFile(file);
                                }
                              }}
                            />
                          </td>
                        ) : null}
                        <td className="ellip" title={file.rel_path}>
                          <FileText size={13} className="row-icon" /> {file.name}
                        </td>
                        <td className="c-year">
                          {file.indexed ? <span className="badge ok">{t("已入库")}</span> : "PDF"}
                        </td>
                        <td className="c-files mono">{humanSize(file.size_bytes)}</td>
                        <td className="c-op">
                          <button
                            className="icon-btn"
                            title={t("更多操作")}
                            onClick={(event) => {
                              event.stopPropagation();
                              openMenu(event, browseFileMenu(file.name, file.rel_path), file.title ?? file.name);
                            }}
                          >
                            <Ellipsis size={14} />
                          </button>
                        </td>
                      </tr>
                    );
                  }}
                />
              </tbody>
            </table>
            {libId && !browseBusy && browse
              && browse.dirs.length === 0 && browse.files.length === 0 ? (
              <EmptyState
                icon={<FolderOpen size={18} />}
                title={t("这一层没有子文件夹或 PDF")}
                hint={t("点面包屑回到上一层，或换一个子文件夹")}
              />
            ) : null}
            {!libId ? (
              <EmptyState
                icon={<FolderOpen size={18} />}
                title={t("先登记一个库")}
                hint={t("在「管理 ▾」里登记一个文献库，文件夹树会出现在这里")}
              />
            ) : null}
          </div>
        </div>
                  ),
                },
              ]),
      ]}
      />

      {/* The overlay lives in a portal: .content is a query container, which also
          makes it the containing block for fixed children — a modal rendered
          inside it would scroll away with the page. */}
      {applyOpen && plan
        ? createPortal(
            <PlanInspector
              plan={plan}
              busy={busy}
              planStep={planStep}
              confirmed={confirmed}
              onConfirmedChange={setConfirmed}
              onCancel={() => setApplyOpen(false)}
              onSubmit={() => void applyPlan()}
              onNotice={onNotice}
              error={applyError}
              task={applyTask}
              aborting={aborting}
              onAbort={() => void abortTask(applyTask?.task_id)}
              onOpenFile={openFile}
              onOpenDir={openDir}
            />,
            document.body,
          )
        : null}

      {/* V3.4-W20：取消登记的二次确认。与审批面板同理走 portal——`.content` 是
          查询容器，也是 fixed 子元素的包含块，留在这里会跟着页面滚走。 */}
      {removeOpen && libId
        ? createPortal(
            <div
              className="modal-back"
              role="presentation"
              onClick={() => {
                if (!removing) setRemoveOpen(false);
              }}
            >
              <div
                className="modal"
                role="dialog"
                aria-modal="true"
                aria-label={t("取消登记文献库")}
                onClick={(event) => event.stopPropagation()}
              >
                <div className="modal-head">
                  <div className="modal-title-row">
                    <span className="card-title">{t("取消登记文献库")}</span>
                    <span className="badge warn">{t("不删文件")}</span>
                  </div>
                  <div className="modal-summary">
                    <span className="summary-item summary-grow">
                      <span className="summary-key">{t("库名")}</span>
                      <span className="summary-val ellip">
                        {removeTarget?.entry?.name ?? libId}
                      </span>
                    </span>
                    <span className="summary-item">
                      <span className="summary-key">{t("已索引文件")}</span>
                      <span className="summary-val mono">
                        {removeTarget?.counts?.files ?? "—"}
                      </span>
                    </span>
                    <span className="summary-item">
                      <span className="summary-key">{t("文献")}</span>
                      <span className="summary-val mono">
                        {removeTarget?.counts?.works ?? "—"}
                      </span>
                    </span>
                  </div>
                  <p
                    className="hint-inline mono ellip"
                    title={removeTarget?.entry?.root_path ?? rootPath}
                  >
                    {removeTarget?.entry?.root_path ?? rootPath}
                  </p>
                </div>
                <div className="modal-body">
                  <div className="danger-note">
                    <strong>{t("仅取消库登记与索引记录")}</strong>
                    <span>
                      {t("硬盘上的 PDF 与文件夹一个都不会被删除，也不会被移动或改名。")}
                    </span>
                  </div>
                  <p className="field-hint">
                    {removeTarget?.counts?.files === 0
                      ? t("这个库还没有索引文件：取消登记会直接移除登记，不产生数据库备份。")
                      : t("取消登记前会自动创建一份数据库在线备份；落在子库目录下的文件会改归子库。")}
                  </p>
                  {removeError ? <p className="hint-inline err">{removeError}</p> : null}
                </div>
                <div className="modal-foot">
                  <span className="hint-inline">
                    {t("确认后这个库会从列表消失，但文件仍在原处，可随时重新登记。")}
                  </span>
                  <span className="spacer" />
                  <button
                    className="btn subtle"
                    disabled={removing}
                    onClick={() => setRemoveOpen(false)}
                  >
                    {t("取消")}
                  </button>
                  <button
                    className="btn danger"
                    disabled={removing}
                    onClick={() => void removeLibraryNow()}
                  >
                    <Trash2 size={13} />{" "}
                    {removing ? t("处理中…") : t("确认取消登记")}
                  </button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {/* V4.3.2-W47B：从库移除记录的二次确认。
          复用 `.modal-back` / `.modal` / `.danger-note`——零新样式，不碰
          `library.css` / `fluent.css`。措辞里**不许出现"删除"**：这个动作只摘
          数据库索引，磁盘上的 PDF 一个字节都不动（AGENTS.md §1.3）。 */}
      {removeTargets?.length
        ? createPortal(
            <div
              className="modal-back"
              role="presentation"
              onClick={() => {
                if (!removingWorks) setRemoveTargets(null);
              }}
            >
              <div
                className="modal"
                role="dialog"
                aria-modal="true"
                aria-label={t("从当前文献库移除记录")}
                onClick={(event) => event.stopPropagation()}
              >
                <div className="modal-head">
                  <div className="modal-title-row">
                    <span className="card-title">{t("从当前文献库移除记录")}</span>
                    <span className="badge warn">{t("不删文件")}</span>
                  </div>
                  <div className="modal-summary">
                    <span className="summary-item summary-grow">
                      <span className="summary-key">{t("文献")}</span>
                      <span className="summary-val mono">{removeTargets.length}</span>
                    </span>
                    <span className="summary-item">
                      <span className="summary-key">{t("缺文件")}</span>
                      <span className="summary-val mono">
                        {removeTargets.filter((work) =>
                          work.files.length > 0 && work.files.every((file) => !file.exists),
                        ).length}
                      </span>
                    </span>
                  </div>
                </div>
                <div className="modal-body">
                  <div className="danger-note">
                    <strong>{t("仅从当前文献库移除数据库索引记录，绝不删除磁盘上的任何 PDF 文件；仍在磁盘上的文件下次扫描时可重新入库。")}</strong>
                  </div>
                  <p className="field-hint">
                    {t("将移除 {n} 篇文献记录", { n: removeTargets.length })}
                  </p>
                  {removeTargets.some((work) =>
                    work.files.length > 0 && work.files.every((file) => !file.exists),
                  ) ? (
                    <p className="hint-inline err">
                      {t("其中 {m} 篇当前磁盘文件缺失（0/1）", {
                        m: removeTargets.filter((work) =>
                          work.files.length > 0 && work.files.every((file) => !file.exists),
                        ).length,
                      })}
                    </p>
                  ) : null}
                </div>
                <div className="modal-foot">
                  <span className="hint-inline">
                    {t("移除后这些文献不再出现在当前库里，磁盘文件仍在原处。")}
                  </span>
                  <span className="spacer" />
                  <button
                    className="btn subtle"
                    disabled={removingWorks}
                    onClick={() => setRemoveTargets(null)}
                  >
                    {t("取消")}
                  </button>
                  <button
                    className="btn"
                    disabled={removingWorks}
                    onClick={() => void removeWorksNow()}
                  >
                    <Unlink size={13} />{" "}
                    {removingWorks ? t("处理中…") : t("确认仅移除索引")}
                  </button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      {/* V4.3.1-W43B：跨库迁移弹窗（先 plan 再 execute，approved 必须显式 true）。 */}
      {migrateOpen ? (
        <MigrateLibraryModal
          libraries={libraries}
          workKeys={migrateKeys}
          currentLibraryId={libId}
          onClose={() => setMigrateOpen(false)}
          onNotice={onNotice}
          onDone={() => {
            setMigrateOpen(false);
            clearSelection();
            void loadLibraries();
            void loadWorks();
            onChanged();
          }}
        />
      ) : null}

      <ContextMenu menu={menu} onClose={closeMenu} />
    </div>
  );
}
