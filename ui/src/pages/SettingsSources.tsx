import { useCallback, useEffect, useMemo, useState } from "react";
import { Lock, RefreshCw, Save, ShieldAlert } from "lucide-react";
import { api } from "../api";
import type { RuntimeConfig, SourceEntry, SourceEnv, SourcesPayload } from "../types";

interface Props {
  onNotice: (text: string) => void;
  onBusy: (busy: boolean) => void;
}

type Draft = Partial<Pick<RuntimeConfig, "workflow_mode" | "proxy_url" | "prefetch_concurrency">>;

const KIND_LABEL: Record<string, string> = {
  builtin: "内置",
  custom: "自定义",
  policy_stub: "策略",
};

const MODES: Array<{ id: "two-stage" | "unattended"; label: string }> = [
  { id: "two-stage", label: "两段式" },
  { id: "unattended", label: "无人值守" },
];

/** Elsevier personal keys — present, but not enough to leave single-page preview. */
const ELSEVIER_PERSONAL_KEYS = ["ELSEVIER_KEY", "ELSEVIER_API_KEY"];
const INSTTOKEN_HINT =
  "仅有个人 Key 时 Elsevier 只返回单页预览，需机构 ELSEVIER_INSTTOKEN 或设置 ELSEVIER_PDF_OPT_IN=1";

function envTitle(item: SourceEnv): string {
  if (item.present) return "已配置";
  if (item.missing) return "缺少该变量，来源无法生效";
  if (item.required) return "未配置";
  return "未配置（可选或等价别名，不影响该源启用）";
}

function needsInstitutionToken(entry: SourceEntry): boolean {
  if (entry.name !== "elsevier_tdm") return false;
  if (entry.missing_env.length !== 1 || entry.missing_env[0] !== "ELSEVIER_INSTTOKEN") {
    return false;
  }
  return entry.env.some(
    (item) => item.present && ELSEVIER_PERSONAL_KEYS.includes(item.name),
  );
}

export default function SettingsSources({ onNotice, onBusy }: Props) {
  const [payload, setPayload] = useState<SourcesPayload | null>(null);
  const [draft, setDraft] = useState<Draft>({});
  const [error, setError] = useState("");
  const [pending, setPending] = useState("");

  const load = useCallback(async (refreshEnv = false) => {
    try {
      const next = await api.get<SourcesPayload>(
        refreshEnv ? "/api/sources?refresh_env=1" : "/api/sources",
      );
      setPayload(next);
      setError("");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "读取失败");
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const runtime = payload?.runtime;
  const value = <K extends keyof Draft>(key: K): Draft[K] | "" =>
    (draft[key] ?? runtime?.[key] ?? "") as Draft[K] | "";

  const dirty = Object.keys(draft).length > 0;

  const toggle = useCallback(
    async (entry: SourceEntry) => {
      if (entry.policy_locked) return;
      setPending(entry.name);
      onBusy(true);
      try {
        await api.post("/api/sources/toggle", {
          name: entry.name,
          enabled: !entry.enabled,
        });
        await load();
        onNotice(`${entry.name} · ${entry.enabled ? "停用" : "启用"}`);
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : "切换失败");
      } finally {
        setPending("");
        onBusy(false);
      }
    },
    [load, onNotice, onBusy],
  );

  const save = useCallback(async () => {
    if (!dirty) return;
    onBusy(true);
    try {
      const body: Draft = {};
      if (draft.workflow_mode !== undefined) body.workflow_mode = draft.workflow_mode;
      if (draft.proxy_url !== undefined) body.proxy_url = draft.proxy_url;
      if (draft.prefetch_concurrency !== undefined) {
        body.prefetch_concurrency = Number(draft.prefetch_concurrency);
      }
      const next = await api.patch<{ ok: boolean; runtime: RuntimeConfig }>(
        "/api/settings/runtime",
        body,
      );
      setPayload((current) => (current ? { ...current, runtime: next.runtime } : current));
      setDraft({});
      onNotice("已保存");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : "保存失败");
    } finally {
      onBusy(false);
    }
  }, [draft, dirty, onNotice, onBusy]);

  const sources = useMemo(() => payload?.sources ?? [], [payload]);

  return (
    <div className="page">
      {error ? <p className="hint-inline err">{error}</p> : null}

      <div className="settings-sources-layout">
      <div className="card">
        <div className="card-head">
          <span className="card-title">来源</span>
          <span className="badge">{sources.length}</span>
          <span className="spacer" />
          <span className="badge">密钥仅存环境变量</span>
          <button
            className="icon-btn"
            title="刷新（含读取最新系统环境变量）"
            onClick={() => void load(true)}
          >
            <RefreshCw size={14} />
          </button>
        </div>

        <div className="source-list">
          {sources.map((entry) => (
            <div key={entry.name} className={`source-row${entry.enabled ? "" : " is-off"}`}>
              <button
                className={`switch${entry.enabled ? " is-on" : ""}`}
                title={
                  entry.policy_locked
                    ? "策略锁定"
                    : `${entry.name}：${entry.enabled ? "已启用" : "已停用"}`
                }
                disabled={entry.policy_locked || pending === entry.name}
                onClick={() => void toggle(entry)}
              >
                <span className="knob" />
              </button>
              <span className="source-name mono" title={entry.description}>
                {entry.display_name || entry.name}
              </span>
              <span className="badge tier">{entry.order_index}</span>
              <span className="badge">{KIND_LABEL[entry.kind] ?? entry.kind}</span>
              {entry.policy_locked ? (
                <span className="badge warn">
                  <Lock size={10} /> 锁定
                </span>
              ) : null}
              {!entry.policy_locked && entry.enabled && !entry.effective_enabled ? (
                needsInstitutionToken(entry) ? (
                  <span className="badge warn" title={INSTTOKEN_HINT}>
                    <ShieldAlert size={10} /> 需机构 Token
                  </span>
                ) : (
                  <span className="badge warn">
                    <ShieldAlert size={10} /> 缺密钥
                  </span>
                )
              ) : null}
              {entry.load_error ? (
                <span className="badge warn mono">{entry.load_error}</span>
              ) : null}
              <span className="spacer" />
              <span className="env-chips">
                {entry.env.map((item) => {
                  const tone = item.present ? " ok" : item.missing ? " warn" : "";
                  return (
                    <span
                      key={item.name}
                      className={`badge mono${tone}`}
                      title={envTitle(item)}
                    >
                      {item.name}
                      {item.present ? " ✓" : item.missing ? " 缺失" : ""}
                    </span>
                  );
                })}
              </span>
            </div>
          ))}
        </div>
        <p className="empty-note">
          启用条件 = 开关打开且所需环境变量齐全；scihub 永久锁定。
        </p>
      </div>

      <div className="card settings-sources-aside">
        <div className="card-head">
          <span className="card-title">运行配置</span>
          <span className="spacer" />
          <button className="btn" disabled={!dirty} onClick={() => setDraft({})}>
            撤销
          </button>
          <button className="btn primary" disabled={!dirty} onClick={() => void save()}>
            <Save size={13} /> 保存
          </button>
        </div>
        <div className="grid-2">
          <div>
            <div className="field">
              <span className="field-label">流水线模式</span>
              <div className="seg">
                {MODES.map((mode) => (
                  <button
                    key={mode.id}
                    className={`seg-item${value("workflow_mode") === mode.id ? " is-active" : ""}`}
                    onClick={() => setDraft((current) => ({ ...current, workflow_mode: mode.id }))}
                  >
                    {mode.label}
                  </button>
                ))}
              </div>
            </div>
            <label className="field">
              <span className="field-label">查源并发</span>
              <input
                className="input number"
                inputMode="numeric"
                value={String(value("prefetch_concurrency"))}
                onChange={(event) =>
                  setDraft((current) => ({
                    ...current,
                    prefetch_concurrency: Number(event.target.value) || 0,
                  }))
                }
              />
              <span className="field-hint">
                {runtime ? `${runtime.prefetch_min} – ${runtime.prefetch_max}` : "1 – 8"}
              </span>
            </label>
          </div>
          <label className="field">
            <span className="field-label">代理地址</span>
            <input
              className="input"
              placeholder="http://127.0.0.1:7890"
              spellCheck={false}
              value={String(value("proxy_url"))}
              onChange={(event) =>
                setDraft((current) => ({ ...current, proxy_url: event.target.value }))
              }
            />
            <span className="field-hint">
              留空跟随系统 · 不写凭证
              {runtime?.proxy_has_credentials ? " · 已脱敏" : ""}
            </span>
          </label>
        </div>
      </div>
      </div>
    </div>
  );
}
