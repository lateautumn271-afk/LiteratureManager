import { useCallback, useEffect, useMemo, useState } from "react";
import { Download, FileJson, FolderOpen, RefreshCw } from "lucide-react";
import { api } from "../api";
import type {
  JobEntry,
  ReviewItem,
  ReviewPayload,
  ReviewValidation,
  SettingsSection,
} from "../types";

interface Props {
  onNotice: (text: string) => void;
  onOpenSettings: (section: SettingsSection) => void;
}

const FILTERS: Array<{ id: string; label: string }> = [
  { id: "attention", label: "需关注" },
  { id: "all", label: "全部" },
  { id: "NEED_REVIEW", label: "NEED_REVIEW" },
  { id: "FAILED", label: "FAILED" },
  { id: "NEED_APPROVAL", label: "NEED_APPROVAL" },
  { id: "SUCCESS", label: "SUCCESS" },
];

const STATE_CLASS: Record<string, string> = {
  SUCCESS: "badge ok",
  FAILED: "badge warn",
  NEED_REVIEW: "badge warn",
  NEED_APPROVAL: "badge accent",
};

const EXPORTS: Array<{ format: string; label: string }> = [
  { format: "csv", label: "CSV" },
  { format: "json", label: "JSON" },
  { format: "doi", label: "DOI 清单" },
  { format: "unresolved", label: "未完成清单" },
];

function stateClass(item: ReviewItem): string {
  if (item.stage === "NEED_REVIEW" || item.stage === "NEED_APPROVAL") {
    return STATE_CLASS[item.stage] ?? "badge";
  }
  return STATE_CLASS[item.state] ?? "badge";
}

function ValidationPanel({ item }: { item: ReviewItem }) {
  const validation: ReviewValidation | null = item.validation;
  if (!validation) {
    return <p className="empty-note">无校验报告</p>;
  }
  const tech = validation.tech;
  const identity = validation.identity;
  return (
    <>
      <div className="card-head">
        <span className="card-title">双重校验</span>
        <span className="spacer" />
        {tech ? <span className="badge mono">{tech.status}</span> : null}
        {identity ? <span className="badge mono">{identity.method}</span> : null}
      </div>
      <dl className="detail">
        <dt>技术</dt>
        <dd className="mono">
          {tech
            ? `${tech.page_count} 页 · ${tech.has_text_layer ? "有文本层" : "无文本层"}${
                tech.is_image_scan ? " · 扫描版" : ""
              }`
            : "—"}
        </dd>
        <dt>哈希</dt>
        <dd className="mono ellip" title={tech?.sha256 ?? ""}>
          {tech?.sha256 ? tech.sha256.slice(0, 16) : "—"}
        </dd>
        <dt>异常</dt>
        <dd>{tech?.anomalies.length ? tech.anomalies.join(", ") : "—"}</dd>
        <dt>身份</dt>
        <dd className="mono">
          {identity
            ? `标题 ${(identity.title_similarity ?? 0).toFixed(2)} · 作者 ${
                identity.author_family_found ? "命中" : "未中"
              } · 年份 ${identity.year_found ? "命中" : "未中"}`
            : "—"}
        </dd>
        <dt>归档</dt>
        <dd className="mono ellip" title={item.archived_rel_path ?? ""}>
          {item.archived_rel_path ?? "—"}
        </dd>
      </dl>
    </>
  );
}

export default function ReviewReportsPage({ onNotice, onOpenSettings }: Props) {
  const [jobs, setJobs] = useState<JobEntry[]>([]);
  const [jobId, setJobId] = useState<string>("latest");
  const [filter, setFilter] = useState("attention");
  const [data, setData] = useState<ReviewPayload | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const loadJobs = useCallback(async () => {
    try {
      const payload = await api.get<{ ok: boolean; jobs: JobEntry[] }>("/api/jobs?limit=20");
      setJobs(payload.jobs ?? []);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "读取作业失败");
    }
  }, []);

  const loadItems = useCallback(async () => {
    setBusy(true);
    setError("");
    try {
      const params = new URLSearchParams({ job_id: jobId, state: filter });
      const payload = await api.get<ReviewPayload>(`/api/review/items?${params.toString()}`);
      setData(payload);
      setSelectedId((current) =>
        payload.items.some((item) => item.job_item_id === current)
          ? current
          : payload.items[0]?.job_item_id ?? null,
      );
    } catch (caught) {
      setData(null);
      setError(caught instanceof Error ? caught.message : "读取条目失败");
    } finally {
      setBusy(false);
    }
  }, [jobId, filter]);

  useEffect(() => {
    void loadJobs();
  }, [loadJobs]);

  useEffect(() => {
    void loadItems();
  }, [loadItems]);

  const selected: ReviewItem | null = useMemo(
    () => data?.items.find((item) => item.job_item_id === selectedId) ?? null,
    [data, selectedId],
  );

  const exportReport = useCallback(
    async (format: string) => {
      try {
        const payload = await api.post<{ ok: boolean; path: string }>("/api/reports/export", {
          format,
          job_id: data?.job_id ?? jobId,
        });
        onNotice(payload.path);
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : "导出失败");
      }
    },
    [data, jobId, onNotice],
  );

  const openReports = useCallback(async () => {
    try {
      const payload = await api.post<{ ok: boolean; path: string }>("/api/reports/open-dir", {});
      onNotice(payload.path);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "打开失败");
    }
  }, [onNotice]);

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">待核实与报告</h2>
        <span className="badge">{data?.counts.total ?? 0} 条目</span>
        {data ? <span className="badge accent">{data.counts.shown}</span> : null}
        <span className="spacer" />
        {error ? <span className="hint-inline err">{error}</span> : null}
      </div>

      <div className="card tight">
        <div className="toolbar">
          <select
            className="input select"
            value={jobId}
            onChange={(event) => setJobId(event.target.value)}
            title="选择作业"
          >
            <option value="latest">最新</option>
            {jobs.map((job) => (
              <option key={job.id} value={String(job.id)}>
                #{job.id} · {job.kind} · {job.state} · {job.total}
              </option>
            ))}
          </select>
          <div className="chips">
            {FILTERS.map((item) => (
              <button
                key={item.id}
                className={`chip${filter === item.id ? " is-active" : ""}`}
                onClick={() => setFilter(item.id)}
              >
                {item.label}
              </button>
            ))}
          </div>
          <span className="spacer" />
          <button className="icon-btn" title="刷新" onClick={() => void loadItems()} disabled={busy}>
            <RefreshCw size={15} />
          </button>
          {EXPORTS.map((item) => (
            <button
              key={item.format}
              className="btn"
              title={`导出 ${item.label}`}
              onClick={() => void exportReport(item.format)}
            >
              <Download size={12} /> {item.label}
            </button>
          ))}
          <button className="btn subtle" title="打开报告目录" onClick={() => void openReports()}>
            <FolderOpen size={13} />
          </button>
        </div>
      </div>

      <div className="split">
        <div className="card">
          <div className="card-head">
            <span className="card-title">条目</span>
            <span className="spacer" />
            <button className="btn subtle" onClick={() => onOpenSettings("sources")}>
              <FileJson size={12} /> 数据源
            </button>
          </div>
          <div className="table-wrap tall">
            <table className="table">
              <thead>
                <tr>
                  <th>DOI</th>
                  <th className="c-status">状态</th>
                  <th className="c-stage">阶段</th>
                  <th className="c-source">来源</th>
                  <th className="c-error">错误码</th>
                </tr>
              </thead>
              <tbody>
                {(data?.items ?? []).map((item) => (
                  <tr
                    key={item.job_item_id}
                    className={`is-clickable${item.job_item_id === selectedId ? " is-selected" : ""}`}
                    onClick={() => setSelectedId(item.job_item_id)}
                  >
                    <td className="mono ellip" title={item.doi ?? ""}>
                      {item.doi ?? "—"}
                    </td>
                    <td className="c-status">
                      <span className={stateClass(item)}>{item.state}</span>
                    </td>
                    <td className="c-stage mono">{item.stage}</td>
                    <td className="c-source ellip">{item.source ?? "—"}</td>
                    <td className="c-error mono ellip" title={item.error_code ?? ""}>
                      {item.error_code ?? "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {(data?.items.length ?? 0) === 0 ? (
              <p className="empty-note">{busy ? "读取中" : "此筛选下没有条目"}</p>
            ) : null}
          </div>
        </div>

        <div className="card">
          {selected ? (
            <>
              <div className="card-head">
                <span className="card-title ellip" title={selected.title ?? ""}>
                  {selected.title || selected.doi || "—"}
                </span>
                <span className="spacer" />
                <span className="badge mono">{selected.doi ?? "—"}</span>
              </div>
              <ValidationPanel item={selected} />
            </>
          ) : (
            <p className="empty-note">选择一行</p>
          )}
        </div>
      </div>
    </div>
  );
}
