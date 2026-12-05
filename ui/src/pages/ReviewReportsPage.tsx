import { useCallback, useEffect, useMemo, useState } from "react";
import { Download, FileJson, FolderOpen, RefreshCw } from "lucide-react";
import { api } from "../api";
import ActivityBar from "../components/ActivityBar";
import ModuleGrid, { type GridPreset } from "../components/ModuleGrid";
import type {
  JobEntry,
  ReviewItem,
  ReviewPayload,
  ReviewValidation,
  SettingsSection,
} from "../types";
import { useT } from "../i18n";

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

const PRESETS: GridPreset[] = [
  {
    id: "balanced",
    label: "均衡",
    hint: "条目 8 · 右侧核对+分布上下填满",
    sizes: {
      toolbar: { w: 12, h: 1 },
      items: { w: 8, h: 4 },
      summary: { w: 4, h: 2 },
      evidence: { w: 4, h: 2 },
    },
  },
  {
    id: "list",
    label: "列表优先",
    hint: "宽表在上 · 下方并排",
    sizes: {
      toolbar: { w: 12, h: 1 },
      items: { w: 12, h: 4 },
      summary: { w: 6, h: 2 },
      evidence: { w: 6, h: 2 },
    },
  },
  {
    id: "evidence",
    label: "核对优先",
    hint: "左条目 5 · 右校验 7",
    order: ["toolbar", "items", "evidence", "summary"],
    sizes: {
      toolbar: { w: 12, h: 1 },
      items: { w: 5, h: 4 },
      evidence: { w: 7, h: 2 },
      summary: { w: 7, h: 2 },
    },
  },
];

/** Stable order for the state histogram, so the bars do not jump between loads. */
const STATE_ORDER = ["SUCCESS", "NEED_REVIEW", "NEED_APPROVAL", "FAILED"];

function stateClass(item: ReviewItem): string {
  if (item.stage === "NEED_REVIEW" || item.stage === "NEED_APPROVAL") {
    return STATE_CLASS[item.stage] ?? "badge";
  }
  return STATE_CLASS[item.state] ?? "badge";
}

function ValidationPanel({ item }: { item: ReviewItem }) {
  const t = useT();
  const validation: ReviewValidation | null = item.validation;
  if (!validation) {
    return <p className="empty-note">{t("无校验报告")}</p>;
  }
  const tech = validation.tech;
  const identity = validation.identity;
  return (
    <>
      <div className="card-head">
        <span className="card-title">{t("双重校验")}</span>
        <span className="spacer" />
        {tech ? <span className="badge mono">{tech.status}</span> : null}
        {identity ? <span className="badge mono">{identity.method}</span> : null}
      </div>
      <dl className="detail">
        <dt>{t("技术")}</dt>
        <dd className="mono">
          {tech
            ? `${t("{n} 页", { n: tech.page_count })} · ${
                tech.has_text_layer ? t("有文本层") : t("无文本层")
              }${tech.is_image_scan ? t(" · 扫描版") : ""}`
            : "—"}
        </dd>
        <dt>{t("哈希")}</dt>
        <dd className="mono ellip" title={tech?.sha256 ?? ""}>
          {tech?.sha256 ? tech.sha256.slice(0, 16) : "—"}
        </dd>
        <dt>{t("异常")}</dt>
        <dd>{tech?.anomalies.length ? tech.anomalies.join(", ") : "—"}</dd>
        <dt>{t("身份")}</dt>
        <dd className="mono">
          {identity
            ? `${t("标题 {score}", { score: (identity.title_similarity ?? 0).toFixed(2) })} · ${
                t("作者")
              } ${identity.author_family_found ? t("命中") : t("未中")} · ${
                t("年份")
              } ${identity.year_found ? t("命中") : t("未中")}`
            : "—"}
        </dd>
        <dt>{t("归档")}</dt>
        <dd className="mono ellip" title={item.archived_rel_path ?? ""}>
          {item.archived_rel_path ?? "—"}
        </dd>
      </dl>
    </>
  );
}

export default function ReviewReportsPage({ onNotice, onOpenSettings }: Props) {
  const t = useT();
  const presets = PRESETS.map((preset) => ({
    ...preset,
    label: t(preset.label),
    hint: preset.hint ? t(preset.hint) : undefined,
  }));
  const [jobs, setJobs] = useState<JobEntry[]>([]);
  const [jobId, setJobId] = useState<string>("latest");
  const [filter, setFilter] = useState("attention");
  const [data, setData] = useState<ReviewPayload | null>(null);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [busy, setBusy] = useState(false);
  const [exportStep, setExportStep] = useState("");
  const [error, setError] = useState("");

  const loadJobs = useCallback(async () => {
    try {
      const payload = await api.get<{ ok: boolean; jobs: JobEntry[] }>("/api/jobs?limit=20");
      setJobs(payload.jobs ?? []);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("读取作业失败"));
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
      setError(caught instanceof Error ? caught.message : t("读取条目失败"));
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

  // Straight projection of `counts.by_state` — no extra request, no derived state.
  const stateRows = useMemo(() => {
    const byState = data?.counts.by_state ?? {};
    const states = STATE_ORDER.filter((state) => (byState[state] ?? 0) > 0);
    for (const [state, count] of Object.entries(byState)) {
      if (count > 0 && !states.includes(state)) states.push(state);
    }
    const total = states.reduce((sum, state) => sum + (byState[state] ?? 0), 0) || 1;
    return states.map((state) => ({
      state,
      count: byState[state] ?? 0,
      pct: Math.max(4, Math.round(((byState[state] ?? 0) / total) * 100)),
    }));
  }, [data]);

  const exportReport = useCallback(
    async (format: string) => {
      const label = EXPORTS.find((item) => item.format === format)?.label ?? format;
      setExportStep(t("正在导出 {item}…", { item: t(label) }));
      try {
        const payload = await api.post<{ ok: boolean; path: string }>("/api/reports/export", {
          format,
          job_id: data?.job_id ?? jobId,
        });
        onNotice(payload.path);
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : t("导出失败"));
      } finally {
        setExportStep("");
      }
    },
    [data, jobId, onNotice],
  );

  const openReports = useCallback(async () => {
    try {
      const payload = await api.post<{ ok: boolean; path: string }>("/api/reports/open-dir", {});
      onNotice(payload.path);
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("打开失败"));
    }
  }, [onNotice]);

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">{t("待核实与报告")}</h2>
        <span className="badge">{data?.counts.total ?? 0} {t("条目")}</span>
        {data ? <span className="badge accent">{data.counts.shown}</span> : null}
        <span className="spacer" />
        {error ? <span className="hint-inline err">{error}</span> : null}
      </div>

      {/* 两个页面都叫"核实"，很容易互相找错门：这里说清楚谁管哪一段。 */}
      <p className="stage-note">
        {t("阶段一的引文核对在「发现与导入」里确认；本页只展示阶段二的 NEED_REVIEW、审批请求与作业报告。")}
      </p>

      <ModuleGrid
        page="review"
        presets={presets}
        modules={[
          {
            id: "toolbar",
            title: t("作业与筛选"),
            minW: 4,
            minH: 1,
            node: (
              <div className="card tight">
                <div className="toolbar">
                  <select
                    className="input select"
                    value={jobId}
                    onChange={(event) => setJobId(event.target.value)}
                    title={t("选择作业")}
                  >
                    <option value="latest">{t("最新")}</option>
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
                        {t(item.label)}
                      </button>
                    ))}
                  </div>
                  <span className="spacer" />
                  <button
                    className="icon-btn"
                    title={t("刷新")}
                    onClick={() => void loadItems()}
                    disabled={busy}
                  >
                    <RefreshCw size={15} />
                  </button>
                  {EXPORTS.map((item) => (
                    <button
                      key={item.format}
                      className="btn"
                      title={t("导出 {item}", { item: t(item.label) })}
                      disabled={Boolean(exportStep)}
                      onClick={() => void exportReport(item.format)}
                    >
                      <Download size={12} /> {t(item.label)}
                    </button>
                  ))}
                  <button
                    className="btn subtle"
                    title={t("打开报告目录")}
                    onClick={() => void openReports()}
                  >
                    <FolderOpen size={13} />
                  </button>
                </div>
                {exportStep ? <ActivityBar label={exportStep} stepKey={exportStep} /> : null}
              </div>
            ),
          },
          {
            id: "items",
            title: t("条目列表"),
            minW: 4,
            minH: 2,
            node: (
              <div className="card">
                <div className="card-head">
                  <span className="card-title">{t("条目")}</span>
                  <span className="spacer" />
                  <button className="btn subtle" onClick={() => onOpenSettings("sources")}>
                    <FileJson size={12} /> {t("数据源")}
                  </button>
                </div>
                <div className="table-wrap tall">
                  <table className="table">
                    <thead>
                      <tr>
                        <th>DOI</th>
                        <th className="c-status">{t("状态")}</th>
                        <th className="c-stage">{t("阶段")}</th>
                        <th className="c-source">{t("来源")}</th>
                        <th className="c-error">{t("错误码")}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {(data?.items ?? []).map((item) => (
                        <tr
                          key={item.job_item_id}
                          className={`is-clickable${
                            item.job_item_id === selectedId ? " is-selected" : ""
                          }`}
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
                    <p className="empty-note">{busy ? t("读取中") : t("此筛选下没有条目")}</p>
                  ) : null}
                </div>
              </div>
            ),
          },
          {
            id: "summary",
            title: t("状态分布"),
            minW: 3,
            minH: 2,
            node: (
              <div className="card">
                <div className="card-head">
                  <span className="card-title">{t("状态分布")}</span>
                  <span className="spacer" />
                  <span className="badge">{data?.counts.total ?? 0} {t("总计")}</span>
                  <span className="badge accent">{data?.counts.shown ?? 0} {t("当前")}</span>
                </div>
                <div className="dist">
                  {stateRows.map((row) => (
                    <button
                      key={row.state}
                      className={`dist-row${filter === row.state ? " is-active" : ""}`}
                      title={t("只看 {state}", { state: row.state })}
                      onClick={() => setFilter(row.state)}
                    >
                      <span className="dist-name mono ellip">{row.state}</span>
                      <span className="dist-track">
                        <i style={{ width: `${row.pct}%` }} />
                      </span>
                      <span className="dist-count mono">{row.count}</span>
                    </button>
                  ))}
                  {stateRows.length === 0 ? <p className="empty-note">{t("暂无条目")}</p> : null}
                </div>
                {data && Object.keys(data.counts.by_stage ?? {}).length ? (
                  <div className="dist-stages">
                    {Object.entries(data.counts.by_stage).map(([stage, count]) => (
                      <span key={stage} className="badge mono">
                        {stage} {count}
                      </span>
                    ))}
                  </div>
                ) : null}
                <p className="dist-note">{t("只读统计 · 点击一行即按该状态筛选")}</p>
              </div>
            ),
          },
          {
            id: "evidence",
            title: t("校验与归档"),
            minW: 3,
            minH: 2,
            node: (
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
                  <p className="empty-note">{t("选择一行")}</p>
                )}
              </div>
            ),
          },
        ]}
      />
    </div>
  );
}
