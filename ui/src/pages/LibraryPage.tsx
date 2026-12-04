import { useCallback, useEffect, useMemo, useState } from "react";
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
  Search,
  Trash2,
  Type,
} from "lucide-react";
import { api } from "../api";
import ActivityBar from "../components/ActivityBar";
import { ContextMenu, copyText, useContextMenu, type MenuItem } from "../components/ContextMenu";
import ModuleGrid, { type GridPreset } from "../components/ModuleGrid";
import type {
  LibraryBrowsePayload,
  LibraryEntry,
  LibraryWork,
  LibraryWorkFile,
  LibraryWorksPayload,
  PlanPayload,
} from "../types";

interface Props {
  onChanged: () => void;
  onNotice: (text: string) => void;
}

const KIND_LABEL: Record<string, string> = { dedup: "去重", organize: "整理" };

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

export default function LibraryPage({ onChanged, onNotice }: Props) {
  const [libraries, setLibraries] = useState<LibraryEntry[]>([]);
  const [libId, setLibId] = useState("");
  const [data, setData] = useState<LibraryWorksPayload | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [query, setQuery] = useState("");
  const [debounced, setDebounced] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [register, setRegister] = useState(false);
  const [regName, setRegName] = useState("");
  const [regPath, setRegPath] = useState("");
  const [recursive, setRecursive] = useState(false);
  const [plan, setPlan] = useState<PlanPayload | null>(null);
  const [planBusy, setPlanBusy] = useState(false);
  const [planStep, setPlanStep] = useState("");
  const [applyOpen, setApplyOpen] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const [mode, setMode] = useState<"works" | "browse">("works");
  const [browsePath, setBrowsePath] = useState("");
  const [browse, setBrowse] = useState<LibraryBrowsePayload | null>(null);
  const [browseBusy, setBrowseBusy] = useState(false);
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
    setBusy(true);
    setError("");
    try {
      const params = new URLSearchParams({ limit: "300" });
      if (debounced) params.set("q", debounced);
      const payload = await api.get<LibraryWorksPayload>(
        `/api/libraries/${encodeURIComponent(libId)}/works?${params.toString()}`,
      );
      setData(payload);
      setSelectedId((current) =>
        payload.items.some((item) => item.work_id === current)
          ? current
          : payload.items[0]?.work_id ?? null,
      );
    } catch (caught) {
      setData(null);
      setError(caught instanceof Error ? caught.message : "读取失败");
    } finally {
      setBusy(false);
    }
  }, [libId, debounced]);

  useEffect(() => {
    void loadLibraries().catch((caught) =>
      setError(caught instanceof Error ? caught.message : "读取库失败"),
    );
  }, [loadLibraries]);

  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(query.trim()), 260);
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
      setError(caught instanceof Error ? caught.message : "读取目录失败");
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

  const registerLibrary = useCallback(async () => {
    if (!regName.trim() || !regPath.trim()) {
      setError("名称与路径必填");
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
      onNotice(`已登记 · ${payload.library.name}`);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "登记失败");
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
        onNotice("已打开");
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : "打开失败");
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
        onNotice("已打开目录");
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : "打开目录失败");
      }
    },
    [libId, onNotice],
  );

  const makePlan = useCallback(
    async (kind: "dedup" | "organize") => {
      if (!libId) return;
      setPlanBusy(true);
      setPlanStep(`正在扫描并生成${KIND_LABEL[kind]}计划（只读，不改动文件）…`);
      setError("");
      try {
        const payload = await api.post<PlanPayload>(
          `/api/libraries/${encodeURIComponent(libId)}/plan`,
          { kind, recursive },
        );
        setPlan(payload);
        setApplyOpen(false);
        setConfirmed(false);
        onNotice(payload.summary.total ? `${KIND_LABEL[kind]} · ${payload.summary.total} 项` : "无动作");
      } catch (caught) {
        setPlan(null);
        setError(caught instanceof Error ? caught.message : "生成计划失败");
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
    setPlanStep(`正在执行${KIND_LABEL[plan.kind] ?? plan.kind} · ${plan.summary.total} 项…`);
    setError("");
    try {
      const summary = `${KIND_LABEL[plan.kind] ?? plan.kind} · ${plan.summary.total} 项 · ${sha12(plan.plan_sha256)}`;
      const payload = await api.post<{ ok: boolean; count: number }>(
        `/api/libraries/${encodeURIComponent(libId)}/apply`,
        { plan_sha256: plan.plan_sha256, confirm_summary: summary },
      );
      setPlan(null);
      setApplyOpen(false);
      setConfirmed(false);
      onNotice(`已执行 · ${payload.count} 项`);
      await loadWorks();
      onChanged();
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "执行失败");
    } finally {
      setBusy(false);
      setPlanStep("");
    }
  }, [plan, confirmed, libId, loadWorks, onChanged, onNotice]);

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

  const copy = useCallback(
    async (value: string | null | undefined, label: string) => {
      const ok = await copyText(String(value ?? ""));
      if (ok) onNotice(`已复制${label}`);
      else setError("复制失败：剪贴板不可用");
    },
    [onNotice],
  );

  const workMenu = useCallback(
    (work: LibraryWork, file?: LibraryWorkFile): MenuItem[] => {
      const target = file ?? work.files.find((item) => item.exists) ?? work.files[0] ?? null;
      return [
        {
          id: "open",
          label: "打开 PDF",
          icon: <FileText size={13} />,
          disabled: !target?.exists,
          onSelect: () => {
            if (target?.exists) void openFile(target.rel_path);
          },
        },
        {
          id: "folder",
          label: "打开所在文件夹",
          icon: <FolderOpen size={13} />,
          disabled: !target,
          onSelect: () => {
            if (target) void openDir(dirname(target.rel_path));
          },
        },
        {
          id: "path",
          label: "复制完整路径",
          icon: <Copy size={13} />,
          disabled: !target,
          onSelect: () => void copy(fullPath(target?.rel_path ?? ""), "完整路径"),
        },
        {
          id: "doi",
          label: "复制 DOI",
          icon: <Hash size={13} />,
          separatorBefore: true,
          disabled: !work.doi,
          onSelect: () => void copy(work.doi, " DOI"),
        },
        {
          id: "title",
          label: "复制标题",
          icon: <Type size={13} />,
          disabled: !work.title,
          onSelect: () => void copy(work.title, "标题"),
        },
      ];
    },
    [copy, fullPath, openDir, openFile],
  );

  const dirMenu = useCallback(
    (name: string, relPath: string): MenuItem[] => [
      {
        id: "enter",
        label: "进入文件夹",
        icon: <ChevronRight size={13} />,
        onSelect: () => setBrowsePath(relPath),
      },
      {
        id: "reveal",
        label: "在资源管理器打开",
        icon: <FolderOpen size={13} />,
        onSelect: () => void openDir(relPath),
      },
      {
        id: "path",
        label: "复制完整路径",
        icon: <Copy size={13} />,
        separatorBefore: true,
        onSelect: () => void copy(fullPath(relPath), "完整路径"),
      },
      {
        id: "name",
        label: "复制文件夹名",
        icon: <Type size={13} />,
        onSelect: () => void copy(name, "文件夹名"),
      },
    ],
    [copy, fullPath, openDir],
  );

  const browseFileMenu = useCallback(
    (name: string, relPath: string): MenuItem[] => [
      {
        id: "open",
        label: "打开 PDF",
        icon: <FileText size={13} />,
        onSelect: () => void openFile(relPath),
      },
      {
        id: "reveal",
        label: "在资源管理器打开所在文件夹",
        icon: <FolderOpen size={13} />,
        onSelect: () => void openDir(dirname(relPath)),
      },
      {
        id: "path",
        label: "复制完整路径",
        icon: <Copy size={13} />,
        separatorBefore: true,
        onSelect: () => void copy(fullPath(relPath), "完整路径"),
      },
      {
        id: "name",
        label: "复制文件名",
        icon: <Type size={13} />,
        onSelect: () => void copy(name, "文件名"),
      },
    ],
    [copy, fullPath, openDir, openFile],
  );

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">文献库</h2>
        <span className="badge accent">{libraries.length} 库</span>
        <span className="badge">{data?.counts.works ?? 0} 文献</span>
        <span className="badge">{data?.counts.files ?? 0} 文件</span>
        {data?.counts.missing ? (
          <span className="badge warn">{data.counts.missing} 缺文件</span>
        ) : null}
        <span className="spacer" />
        {error ? <span className="hint-inline err">{error}</span> : null}
      </div>

      <ModuleGrid
        page={mode === "works" ? "library" : "library-dir"}
        presets={PRESETS}
        modules={[
          {
            id: "toolbar",
            title: "库选择与搜索",
            minW: 4,
            minH: 1,
            node: (
      <div className="card tight">
        <div className="toolbar">
          <select
            className="input select"
            value={libId}
            onChange={(event) => {
              setLibId(event.target.value);
              setPlan(null);
              setBrowsePath("");
              setBrowse(null);
            }}
            title="选择库"
          >
            {libraries.length === 0 ? <option value="">未登记</option> : null}
            {libraries.map((item) => (
              <option key={item.id} value={item.id}>
                {item.name}
              </option>
            ))}
          </select>
          <div className="seg" role="tablist">
            <button
              className={`seg-item${mode === "works" ? " is-active" : ""}`}
              title="按已入库文献浏览"
              onClick={() => setMode("works")}
            >
              已入库
            </button>
            <button
              className={`seg-item${mode === "browse" ? " is-active" : ""}`}
              title="按磁盘目录逐层浏览"
              onClick={() => setMode("browse")}
            >
              目录浏览
            </button>
          </div>
          {mode === "works" ? (
            <label className="search">
              <Search size={13} />
              <input
                className="input bare"
                placeholder="DOI / 标题 / 作者 / 年份 / 文件名"
                value={query}
                onChange={(event) => setQuery(event.target.value)}
              />
            </label>
          ) : null}
          <button
            className="icon-btn"
            title="刷新"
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
                ? "在资源管理器中打开当前目录"
                : "在资源管理器中打开库根目录"
            }
            onClick={() => void openDir(mode === "browse" ? browsePath : "")}
          >
            <FolderTree size={13} /> 打开目录
          </button>
          <button
            className={`btn${register ? " subtle" : ""}`}
            onClick={() => setRegister((current) => !current)}
          >
            <Plus size={13} /> 登记库
          </button>
        </div>
        {register ? (
          <div className="toolbar">
            <input
              className="input"
              placeholder="名称"
              value={regName}
              onChange={(event) => setRegName(event.target.value)}
            />
            <input
              className="input wide"
              placeholder="本地路径"
              value={regPath}
              spellCheck={false}
              onChange={(event) => setRegPath(event.target.value)}
            />
            <button className="btn primary" disabled={busy} onClick={() => void registerLibrary()}>
              登记
            </button>
          </div>
        ) : null}
      </div>
            ),
          },
          ...(mode === "works"
            ? [
                {
                  id: "list",
                  title: "文献列表",
                  minW: 4,
                  minH: 2,
                  node: (
        <div className="card">
          <div className="card-head">
            <span className="card-title">文献</span>
            <span className="badge">{data?.total ?? 0}</span>
            <span className="spacer" />
            {planBusy ? <span className="hint-inline">生成中</span> : null}
          </div>
          <div className="table-wrap tall">
            <table className="table">
              <thead>
                <tr>
                  <th>DOI</th>
                  <th>标题</th>
                  <th className="c-author">作者</th>
                  <th className="c-year">年</th>
                  <th className="c-files">文件</th>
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
                          title="更多操作"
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
              <p className="empty-note">{busy ? "读取中" : "无匹配文献"}</p>
            ) : null}
            {!libId ? <p className="empty-note">先登记一个库</p> : null}
          </div>
        </div>
                  ),
                },
                {
                  id: "detail",
                  title: "文献详情",
                  minW: 3,
                  minH: 2,
                  node: (
        <div className="card">
          <div className="card-head">
            <span className="card-title">详情</span>
            <span className="spacer" />
            {selected?.files[0]?.exists ? (
              <button
                className="btn subtle"
                onClick={() => void openFile(selected.files[0].rel_path)}
              >
                <FolderOpen size={13} /> 打开 PDF
              </button>
            ) : null}
          </div>
          {selected ? (
            <>
              <dl className="detail">
                <dt>标题</dt>
                <dd>{selected.title || "—"}</dd>
                <dt>作者</dt>
                <dd>{selected.authors.length ? selected.authors.join(", ") : "—"}</dd>
                <dt>年份</dt>
                <dd className="mono">{selected.year ?? "—"}</dd>
                <dt>期刊</dt>
                <dd>{selected.journal || "—"}</dd>
                <dt>DOI</dt>
                <dd className="mono">{selected.doi ?? "—"}</dd>
                <dt>类型</dt>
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
                    {file.is_primary ? <span className="badge accent">主</span> : null}
                    <button
                      className="icon-btn"
                      title="更多操作"
                      onClick={(event) => openMenu(event, workMenu(selected, file), file.rel_path)}
                    >
                      <Ellipsis size={14} />
                    </button>
                  </div>
                ))}
              </div>
            </>
          ) : (
            <p className="empty-note">选择一行</p>
          )}
        </div>
                  ),
                },
                {
                  id: "maintenance",
                  title: "去重与整理",
                  minW: 3,
                  minH: 1,
                  node: (
      <div className="card">
        <div className="card-head">
          <span className="card-title">维护</span>
          <span className="spacer" />
          <label className="toggle" title="整理时包含子目录">
            <input
              type="checkbox"
              checked={recursive}
              onChange={(event) => setRecursive(event.target.checked)}
            />
            递归
          </label>
          <button
            className="btn"
            disabled={!libId || planBusy}
            onClick={() => void makePlan("dedup")}
          >
            <Trash2 size={13} /> 去重计划
          </button>
          <button
            className="btn"
            disabled={!libId || planBusy}
            onClick={() => void makePlan("organize")}
          >
            <ListChecks size={13} /> 整理计划
          </button>
        </div>
        {planStep && !applyOpen ? <ActivityBar label={planStep} stepKey={planStep} /> : null}

        {plan ? (
          <>
            <div className="toolbar">
              <span className="badge accent">{KIND_LABEL[plan.kind] ?? plan.kind}</span>
              <span className="badge">{plan.summary.total} 动作</span>
              <span className="badge mono" title={plan.plan_sha256}>
                {sha12(plan.plan_sha256)}
              </span>
              {plan.summary.bytes ? (
                <span className="badge">{(plan.summary.bytes / 1048576).toFixed(1)} MiB</span>
              ) : null}
              {plan.review_required.length ? (
                <span className="badge warn">{plan.review_required.length} 需人工</span>
              ) : null}
              <span className="spacer" />
              <button className="btn" onClick={() => setPlan(null)}>
                放弃
              </button>
              <button
                className="btn primary"
                disabled={!plan.summary.total}
                onClick={() => setApplyOpen(true)}
              >
                <FileSearch size={13} /> 审批并执行
              </button>
            </div>
            <div className="table-wrap">
              <table className="table">
                <thead>
                  <tr>
                    <th className="c-op">动作</th>
                    <th>源</th>
                    <th>目标</th>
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
              {plan.actions.length === 0 ? <p className="empty-note">无动作</p> : null}
            </div>
          </>
        ) : (
          <p className="empty-note">生成计划只读，不改动文件</p>
        )}
      </div>
                  ),
                },
              ]
            : [
                {
                  id: "directory",
                  title: "目录浏览",
                  minW: 4,
                  minH: 2,
                  node: (
        <div className="card">
          <div className="card-head">
            <span className="card-title">目录</span>
            <span className="spacer" />
            {browseBusy ? <span className="hint-inline">读取中</span> : null}
            <span className="badge">{browse?.dirs.length ?? 0} 文件夹</span>
            <span className="badge">{browse?.files.length ?? 0} PDF</span>
            <button
              className="icon-btn"
              title="在资源管理器打开当前目录"
              disabled={!libId}
              onClick={() => void openDir(browsePath)}
            >
              <FolderOpen size={14} />
            </button>
          </div>

          <div className="crumbs">
            {(browse?.breadcrumbs ?? [{ name: "库根", rel_path: "" }]).map((crumb, index, all) => (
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
                  <th>名称</th>
                  <th className="c-year">类型</th>
                  <th className="c-files">大小</th>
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
                    <td className="c-year">文件夹</td>
                    <td className="c-files">—</td>
                    <td className="c-op">
                      <button
                        className="icon-btn"
                        title="更多操作"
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
                      {file.indexed ? <span className="badge ok">已入库</span> : "PDF"}
                    </td>
                    <td className="c-files mono">{humanSize(file.size_bytes)}</td>
                    <td className="c-op">
                      <button
                        className="icon-btn"
                        title="更多操作"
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
              <p className="empty-note">这一层没有子文件夹或 PDF</p>
            ) : null}
            {!libId ? <p className="empty-note">先登记一个库</p> : null}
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
            <div className="modal-back" onMouseDown={() => setApplyOpen(false)}>
              <div className="modal" role="dialog" onMouseDown={(event) => event.stopPropagation()}>
                <div className="card-head">
                  <span className="card-title">审批执行</span>
                  <span className="badge warn">ADR-0003</span>
                  <span className="spacer" />
                  <span className="badge mono">{sha12(plan.plan_sha256)}</span>
                </div>
                <dl className="detail">
                  <dt>类型</dt>
                  <dd>{KIND_LABEL[plan.kind] ?? plan.kind}</dd>
                  <dt>动作</dt>
                  <dd className="mono">{plan.summary.total}</dd>
                  <dt>分布</dt>
                  <dd className="mono">
                    {Object.entries(plan.summary.by_type ?? {})
                      .filter(([, count]) => count)
                      .map(([name, count]) => `${name} ${count}`)
                      .join(" · ") || "—"}
                  </dd>
                  <dt>影响</dt>
                  <dd>
                    {plan.kind === "dedup" ? "删除重复副本" : "移动并重命名"}
                    {plan.summary.bytes
                      ? ` · ${(plan.summary.bytes / 1048576).toFixed(1)} MiB`
                      : ""}
                  </dd>
                </dl>
                {planStep ? <ActivityBar label={planStep} stepKey={planStep} /> : null}
                <label className="toggle">
                  <input
                    type="checkbox"
                    checked={confirmed}
                    onChange={(event) => setConfirmed(event.target.checked)}
                  />
                  已核对动作列表
                </label>
                <div className="toolbar">
                  <span className="spacer" />
                  <button className="btn" onClick={() => setApplyOpen(false)}>
                    取消
                  </button>
                  <button
                    className="btn primary"
                    disabled={!confirmed || busy}
                    onClick={() => void applyPlan()}
                  >
                    确认审批并执行
                  </button>
                </div>
              </div>
            </div>,
            document.body,
          )
        : null}

      <ContextMenu menu={menu} onClose={closeMenu} />
    </div>
  );
}
