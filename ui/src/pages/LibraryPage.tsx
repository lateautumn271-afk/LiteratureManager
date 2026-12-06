import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import {
  ChevronRight,
  Copy,
  Ellipsis,
  FileSearch,
  FileText,
  FolderOpen,
  FolderTree,
  Hash,
  ListChecks,
  Plus,
  RefreshCw,
  ScanLine,
  Search,
  Sparkles,
  Trash2,
  Type,
  X,
} from "lucide-react";
import { ApiError, api } from "../api";
import ActivityBar from "../components/ActivityBar";
import { ContextMenu, copyText, useContextMenu, type MenuItem } from "../components/ContextMenu";
import ModuleGrid, { type GridPreset } from "../components/ModuleGrid";
import { PlanInspector } from "../components/PlanInspector";
import type {
  AdoptProbe,
  AdoptStatus,
  LibraryBrowsePayload,
  LibraryEntry,
  LibraryWork,
  LibraryWorkFile,
  LibraryWorksPayload,
  PlanPayload,
} from "../types";
import { useT } from "../i18n";

interface Props {
  onChanged: () => void;
  onNotice: (text: string) => void;
  onOpenHelp: (anchor: string) => void;
}

const KIND_LABEL: Record<string, string> = { dedup: "去重", organize: "整理" };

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

function dirname(relPath: string): string {
  const index = relPath.lastIndexOf("/");
  return index < 0 ? "" : relPath.slice(0, index);
}

function humanSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "0 B";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1048576) return `${Math.round(bytes / 1024)} KB`;
  if (bytes < 1073741824) return `${(bytes / 1048576).toFixed(1)} MB`;
  return `${(bytes / 1073741824).toFixed(2)} GB`;
}

export default function LibraryPage({ onChanged, onNotice, onOpenHelp }: Props) {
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
  const [recursive, setRecursive] = useState(false);
  const [plan, setPlan] = useState<PlanPayload | null>(null);
  const [planBusy, setPlanBusy] = useState(false);
  const [planStep, setPlanStep] = useState("");
  const [applyOpen, setApplyOpen] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  // V3.1-W9：执行失败的原因必须留在对话框里；成功则必须在维护卡里留一条
  // 不可忽视的绿条——顶栏提示 4 秒就淡出，用户往往正好错过。
  const [applyError, setApplyError] = useState("");
  const [applyResult, setApplyResult] = useState<
    { kind: string; count: number; skippedUnchanged: number } | null
  >(null);
  const [mode, setMode] = useState<"works" | "browse">("works");
  const [browsePath, setBrowsePath] = useState("");
  const [browse, setBrowse] = useState<LibraryBrowsePayload | null>(null);
  const [browseBusy, setBrowseBusy] = useState(false);
  const [probe, setProbe] = useState<AdoptProbe | null>(null);
  const [adoptOpen, setAdoptOpen] = useState(false);
  const [adoptStatus, setAdoptStatus] = useState<AdoptStatus | null>(null);
  const [adoptEnrich, setAdoptEnrich] = useState(false);
  const [adoptResolve, setAdoptResolve] = useState(false);
  const [adoptError, setAdoptError] = useState("");
  const { menu, openMenu, closeMenu } = useContextMenu();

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
            void refreshAfterAdopt();
          }
        })
        .catch(() => undefined);
    }, 1200);
    return () => window.clearInterval(timer);
  }, [adoptStatus?.running, refreshAfterAdopt]);

  const startAdopt = useCallback(
    async (enrichOnly = false) => {
      if (!libId) return;
      setAdoptError("");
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
        setAdoptError(friendlyError(caught, t) || t("启动入库失败"));
      }
    },
    [libId, adoptEnrich, adoptResolve],
  );

  const cancelAdopt = useCallback(async () => {
    try {
      const payload = await api.post<{ ok: boolean; cancelled: boolean }>(
        "/api/libraries/adopt/cancel",
      );
      if (!payload.cancelled) onNotice(t("没有正在运行的入库任务"));
    } catch (caught) {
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
  }, [libId]);

  const selected: LibraryWork | null = useMemo(
    () => data?.items.find((item) => item.work_id === selectedId) ?? null,
    [data, selectedId],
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
      onNotice(t("已登记 · {name}", { name: payload.library.name }));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("登记失败"));
    } finally {
      setBusy(false);
    }
  }, [regName, regPath, loadLibraries, onChanged, onNotice]);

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

  const makePlan = useCallback(
    async (kind: "dedup" | "organize") => {
      if (!libId) return;
      setPlanBusy(true);
      setPlanStep(t("正在扫描并生成{kind}计划（只读，不改动文件）…", { kind: t(KIND_LABEL[kind]) }));
      setError("");
      // 新计划让上一次的完成横幅失效：它描述的是另一批动作。
      setApplyResult(null);
      setApplyError("");
      try {
        const payload = await api.post<PlanPayload>(
          `/api/libraries/${encodeURIComponent(libId)}/plan`,
          { kind, recursive },
        );
        setPlan(payload);
        setApplyOpen(false);
        setConfirmed(false);
        const skipped = payload.summary.skipped_unchanged ?? 0;
        onNotice(payload.summary.total
          ? t("{kind} · {n} 项", { kind: t(KIND_LABEL[kind]), n: payload.summary.total })
          : skipped > 0
            ? t("全部 {n} 个文件已按规范归位，无需移动", { n: skipped })
            : t("无动作"));
      } catch (caught) {
        setPlan(null);
        setError(caught instanceof Error ? caught.message : t("生成计划失败"));
      } finally {
        setPlanBusy(false);
        setPlanStep("");
      }
    },
    [libId, recursive, onNotice],
  );

  const applyPlan = useCallback(async () => {
    if (!plan || !confirmed) return;
    setBusy(true);
    setPlanStep(t("正在执行{kind} · {n} 项…", {
      kind: t(KIND_LABEL[plan.kind] ?? plan.kind), n: plan.summary.total,
    }));
    setError("");
    setApplyError("");
    try {
      const summary = t("{kind} · {n} 项 · {sha}", {
      kind: t(KIND_LABEL[plan.kind] ?? plan.kind),
      n: plan.summary.total,
      sha: sha12(plan.plan_sha256),
    });
      const payload = await api.post<{ ok: boolean; count: number }>(
        `/api/libraries/${encodeURIComponent(libId)}/apply`,
        { plan_sha256: plan.plan_sha256, confirm_summary: summary },
      );
      const finishedKind = plan.kind;
      const skippedUnchanged = plan.summary.skipped_unchanged ?? 0;
      setPlan(null);
      setApplyOpen(false);
      setConfirmed(false);
      // 关掉弹窗后，确认必须出现在用户视线正落在的地方：维护卡里的绿条。
      setApplyResult({ kind: finishedKind, count: payload.count, skippedUnchanged });
      onNotice(t("{kind}动作已完成 · 共执行 {n} 项", {
        kind: t(KIND_LABEL[finishedKind] ?? finishedKind), n: payload.count,
      }));
      await loadWorks();
      if (mode === "browse") await loadBrowse();
      onChanged();
    } catch (caught) {
      const message = friendlyError(caught, t);
      // 弹窗还开着，原因就显示在弹窗里；页面上的错误条留给取消之后。
      setApplyError(message);
      setError(message);
    } finally {
      setBusy(false);
      setPlanStep("");
    }
  }, [plan, confirmed, libId, loadWorks, loadBrowse, mode, onChanged, onNotice]);

  const rootPath =
    data?.library.root_path ||
    browse?.root_path ||
    libraries.find((item) => item.id === libId)?.root_path ||
    "";

  const adoptRunning = Boolean(adoptStatus?.running);
  const adoptPercent =
    adoptStatus && adoptStatus.total > 0
      ? Math.min(100, Math.round((adoptStatus.processed / adoptStatus.total) * 100))
      : 0;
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
      ];
    },
    [copy, fullPath, openDir, openFile],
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
      <div className="page-head">
        <h2 className="page-title">{t("文献库")}</h2>
        <span className="badge accent">{libraries.length} {t("库")}</span>
        <span className="badge">{data?.counts.works ?? 0} {t("文献")}</span>
        <span className="badge">{data?.counts.files ?? 0} {t("文件")}</span>
        {data?.counts.missing ? (
          <span className="badge warn">{data.counts.missing} {t("缺文件")}</span>
        ) : null}
        <span className="spacer" />
        {error ? <span className="hint-inline err">{error}</span> : null}
      </div>

      <ModuleGrid
        page={mode === "works" ? "library" : "library-dir"}
        presets={presets}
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
        <div className="toolbar">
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
          <div className="seg" role="tablist">
            <button
              className={`seg-item${mode === "works" ? " is-active" : ""}`}
              title={t("按已入库文献浏览")}
              onClick={() => setMode("works")}
            >
              {t("已入库")}
            </button>
            <button
              className={`seg-item${mode === "browse" ? " is-active" : ""}`}
              title={t("按磁盘目录逐层浏览")}
              onClick={() => setMode("browse")}
            >
              {t("目录浏览")}
            </button>
          </div>
          {mode === "works" ? (
            <label className="search">
              <Search size={13} />
              <input
                className="input bare"
                placeholder={t("DOI / 标题 / 作者 / 年份 / 文件名")}
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
          ) : null}
          <button
            className="icon-btn"
            title={t("刷新")}
            onClick={() => void (mode === "browse" ? loadBrowse() : loadWorks())}
            disabled={busy || browseBusy}
          >
            <RefreshCw size={15} />
          </button>
          <span className="spacer" />
          <button
            className="btn"
            disabled={!libId}
            title={
              mode === "browse"
                ? t("在资源管理器中打开当前目录")
                : t("在资源管理器中打开库根目录")
            }
            onClick={() => void openDir(mode === "browse" ? browsePath : "")}
          >
            <FolderTree size={13} /> {t("打开目录")}
          </button>
          <button
            className={`btn${adoptOpen ? " subtle" : ""}`}
            disabled={!libId}
            title={t("扫描库目录里尚未入库的 PDF（只读，不移动不改名）")}
            onClick={() => setAdoptOpen((current) => !current)}
          >
            <ScanLine size={13} /> {t("扫描入库")}
          </button>
          <button
            className={`btn${register ? " subtle" : ""}`}
            onClick={() => setRegister((current) => !current)}
          >
            <Plus size={13} /> {t("登记库")}
          </button>
        </div>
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
            <button className="btn tiny primary" onClick={() => void startAdopt()}>
              {t("扫描入库")}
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
                  disabled={adoptRunning}
                  onChange={(event) => setAdoptEnrich(event.target.checked)}
                />
                {t("扫完后批量补齐 DOI 书目（OpenAlex 50 条/批）")}
              </label>
              <label className="toggle" title={t("只接受标题、年份、作者同时命中的高置信结果")}>
                <input
                  type="checkbox"
                  checked={adoptResolve}
                  disabled={adoptRunning}
                  onChange={(event) => setAdoptResolve(event.target.checked)}
                />
                {t("高置信反查缺失 DOI")}
              </label>
              <span className="spacer" />
              <button
                className="btn primary"
                disabled={adoptRunning}
                onClick={() => void startAdopt(false)}
              >
                <ScanLine size={13} /> {t("本地快扫入库（增量）")}
              </button>
              <button
                className="btn"
                disabled={adoptRunning}
                onClick={() => void startAdopt(true)}
              >
                {t("仅补全已有条目")}
              </button>
              {adoptRunning ? (
                <button className="btn" onClick={() => void cancelAdopt()}>
                  {t("中止")}
                </button>
              ) : null}
            </div>
            {adoptError ? <p className="hint-inline err">{adoptError}</p> : null}
            {adoptStatus && (adoptRunning || adoptStatus.finished_at) ? (
              <>
                <div className="toolbar adopt-stats">
                  <span className="badge accent">
                    {t("阶段 {phase}", { phase: adoptStatus.phase })}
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
                  {adoptStatus.cancelled ? <span className="badge warn">{t("已中止")}</span> : null}
                </div>
                <div className="progress" title={`${adoptPercent}%`}>
                  <div className="progress-fill" style={{ width: `${adoptPercent}%` }} />
                </div>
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
            {planBusy ? <span className="hint-inline">{t("生成中")}</span> : null}
          </div>
          <div className="table-wrap tall">
            <table className="table">
              <thead>
                <tr>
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
                  return (
                    <tr
                      key={item.work_id}
                      className={`is-clickable${item.work_id === selectedId ? " is-selected" : ""}`}
                      onClick={() => setSelectedId(item.work_id)}
                      onContextMenu={(event) => {
                        setSelectedId(item.work_id);
                        openMenu(event, workMenu(item), item.title ?? undefined);
                      }}
                      onDoubleClick={() => {
                        if (primary?.exists) void openFile(primary.rel_path);
                      }}
                    >
                      <td className="mono ellip" title={item.doi ?? ""}>
                        {item.doi ?? "—"}
                      </td>
                      <td className="ellip" title={item.title ?? ""}>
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
              <p className="empty-note">{busy ? t("读取中") : t("无匹配文献")}</p>
            ) : null}
            {!libId ? <p className="empty-note">{t("先登记一个库")}</p> : null}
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
                <dt>{t("类型")}</dt>
                <dd>{selected.kind}</dd>
              </dl>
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
                  node: (
      <div className="card">
        <div className="card-head">
          <span className="card-title">{t("维护")}</span>
          <span className="spacer" />
          <label className="toggle" title={t("整理时包含子目录")}>
            <input
              type="checkbox"
              checked={recursive}
              onChange={(event) => setRecursive(event.target.checked)}
            />
            {t("递归")}
          </label>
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
        {planStep && !applyOpen ? <ActivityBar label={planStep} stepKey={planStep} /> : null}

        {applyResult ? (
          <div className="apply-done">
            <span>
              ✓{" "}
              {t("{kind}动作已完成 · 共执行 {n} 项", {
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

          <div className="table-wrap tall">
            <table className="table">
              <thead>
                <tr>
                  <th>{t("名称")}</th>
                  <th className="c-year">{t("类型")}</th>
                  <th className="c-files">{t("大小")}</th>
                  <th className="c-op" />
                </tr>
              </thead>
              <tbody>
                {(browse?.dirs ?? []).map((dir) => (
                  <tr
                    key={dir.rel_path}
                    className="is-clickable"
                    onClick={() => setBrowsePath(dir.rel_path)}
                    onContextMenu={(event) => openMenu(event, dirMenu(dir.name, dir.rel_path))}
                    onDoubleClick={() => void openDir(dir.rel_path)}
                  >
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
                ))}
                {(browse?.files ?? []).map((file) => (
                  <tr
                    key={file.rel_path}
                    className="is-clickable"
                    onClick={() => void openFile(file.rel_path)}
                    onContextMenu={(event) =>
                      openMenu(event, browseFileMenu(file.name, file.rel_path), file.title ?? file.name)
                    }
                    onDoubleClick={() => void openDir(dirname(file.rel_path))}
                  >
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
                ))}
              </tbody>
            </table>
            {libId && !browseBusy && browse
              && browse.dirs.length === 0 && browse.files.length === 0 ? (
              <p className="empty-note">{t("这一层没有子文件夹或 PDF")}</p>
            ) : null}
            {!libId ? <p className="empty-note">{t("先登记一个库")}</p> : null}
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
            />,
            document.body,
          )
        : null}

      <ContextMenu menu={menu} onClose={closeMenu} />
    </div>
  );
}
