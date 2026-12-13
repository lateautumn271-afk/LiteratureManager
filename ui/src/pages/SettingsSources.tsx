import { useCallback, useEffect, useMemo, useState } from "react";
import { CircleHelp, Lock, RefreshCw, Save, ShieldAlert } from "lucide-react";
import { api } from "../api";
import type { RuntimeConfig, SourceEntry, SourceEnv, SourcesPayload } from "../types";
import { useI18n } from "../i18n";

interface Props {
  onNotice: (text: string) => void;
  onBusy: (busy: boolean) => void;
  onOpenHelp: (anchor: string) => void;
}

type Draft = Partial<Pick<RuntimeConfig, "workflow_mode" | "proxy_url" | "prefetch_concurrency">>;

const KIND_LABEL: Record<string, string> = {
  builtin: "内置",
  custom: "自定义",
  last_resort: "L2",
};

const MODES: Array<{ id: "two-stage" | "unattended"; label: string }> = [
  { id: "two-stage", label: "两段式" },
  { id: "unattended", label: "无人值守" },
];

/** Elsevier personal keys — present, but not enough to leave single-page preview. */
const ELSEVIER_PERSONAL_KEYS = ["ELSEVIER_KEY", "ELSEVIER_API_KEY"];
const INSTTOKEN_HINT =
  "仅有个人 Key 时 Elsevier 只返回单页预览，需机构 ELSEVIER_INSTTOKEN 或设置 ELSEVIER_PDF_OPT_IN=1";

/**
 * V4.3-W40B：L2 门控区的逐字风险告知。
 *
 * 与后端 `SHADOW_FALLBACK_RISK_NOTICE` 一字不差——它是闸门的唯一权威文本，
 * 界面改一个字就会让"看到的"与"实际强制的"分叉。
 */
const SHADOW_RISK_NOTICE =
  "风险告知：影子库（Sci-Hub、LibGen 一类）资源未经版权许可，取用存在法律风险（侵权、机构追责）与安全风险（来源不可控、文件可能被篡改或夹带恶意内容）。开关开启即代表你已知情并自愿承担全部后果；本程序不替你判断合法性。开启后，它只会在 L1 合法渠道全部失败并留痕之后，作为最后备选尝试镜像解析，且不绕过验证码、不开放给 MCP 自动化入口。";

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

export default function SettingsSources({ onNotice, onBusy, onOpenHelp }: Props) {
  const { t, sourceMeta } = useI18n();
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
      setError(caught instanceof Error ? caught.message : t("读取失败"));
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
      const needsConfirm = entry.last_resort && !entry.enabled;
      if (needsConfirm) {
        // 前置强制输出风险告知（ADR-0005 第 3 条）：先告知，再让用户决定。
        // Wave 30B：这一句与后端 SHADOW_FALLBACK_RISK_NOTICE 逐字对齐——它是
        // 闸门的唯一权威文本，前端改一个字都会让「界面看到的」与「实际强制的」分叉。
        const agreed = window.confirm(
          `${t("风险告知：影子库（Sci-Hub、LibGen 一类）资源未经版权许可，取用存在法律风险（侵权、机构追责）与安全风险（来源不可控、文件可能被篡改或夹带恶意内容）。开关开启即代表你已知情并自愿承担全部后果；本程序不替你判断合法性。开启后，它只会在 L1 合法渠道全部失败并留痕之后，作为最后备选尝试镜像解析，且不绕过验证码、不开放给 MCP 自动化入口。")}\n\n${t("确认已跑完 L1 合法渠道、且每条失败原因都已记录？")}`,
        );
        if (!agreed) return;
      }
      setPending(entry.name);
      onBusy(true);
      try {
        await api.post("/api/sources/toggle", {
          name: entry.name,
          enabled: !entry.enabled,
          acknowledge_risk: needsConfirm,
        });
        await load();
        onNotice(`${entry.name} · ${entry.enabled ? t("停用") : t("启用")}`);
      } catch (caught) {
        setError(caught instanceof Error ? caught.message : t("切换失败"));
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
      onNotice(t("已保存"));
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("保存失败"));
    } finally {
      onBusy(false);
    }
  }, [draft, dirty, onNotice, onBusy]);

  const sources = useMemo(() => payload?.sources ?? [], [payload]);
  /* V4.3-W40B：L2 三个子源搬进独立的门控区——它们共用一个总开关，却各自能被
     单独停用，混在 14 个内置源里会把"这一排不一样"这件事藏起来。 */
  const l2Sources = useMemo(() => sources.filter((entry) => entry.last_resort), [sources]);
  const l1Sources = useMemo(() => sources.filter((entry) => !entry.last_resort), [sources]);
  // A first paint with no payload and no error used to look like an empty panel;
  // say out loud that the sources are still on their way.
  const loading = payload === null && !error;

  return (
    <div className="page">
      {error ? <p className="hint-inline err">{error}</p> : null}
      {loading ? <p className="hint-inline">{t("正在加载数据源…")}</p> : null}

      <div className="card l2-gate">
        <div className="card-head">
          <span className="card-title">{t("影子库兜底（L2 最后备选）")}</span>
          <span className="badge warn">
            <Lock size={10} /> {t("默认关闭")}
          </span>
          <span className="spacer" />
          <button
            className="icon-btn mini"
            title={t("查看影子库兜底说明")}
            onClick={() => onOpenHelp("source:scihub")}
          >
            <CircleHelp size={12} />
          </button>
        </div>
        <p className="field-hint">{t(SHADOW_RISK_NOTICE)}</p>
        <div className="l2-source-grid">
          {l2Sources.map((entry) => (
            <div key={entry.name} className={`source-row l2-row${entry.enabled ? "" : " is-off"}`}>
              <button
                className={`switch${entry.enabled ? " is-on" : ""}`}
                role="switch"
                aria-checked={entry.enabled}
                title={t("L2 影子库兜底开关：默认关闭，开启前必须先确认风险告知")}
                disabled={pending === entry.name}
                onClick={() => void toggle(entry)}
              >
                <span className="knob" />
              </button>
              <span className="source-name mono" title={entry.description}>
                {entry.display_name || entry.name}
              </span>
              <span className="badge tier">{entry.order_index}</span>
              <span className="badge">{t(KIND_LABEL[entry.kind] ?? entry.kind)}</span>
              <span className="spacer" />
              <span className="env-chips">
                {entry.env.map((item) => (
                  <span
                    key={item.name}
                    className={`badge mono${item.present ? " ok" : ""}`}
                    title={t(envTitle(item))}
                  >
                    {item.name}
                    {item.present ? " ✓" : ""}
                  </span>
                ))}
              </span>
              <button
                className="icon-btn mini help-dot"
                title={t("查看该数据源配置")}
                onClick={() => onOpenHelp("source:" + entry.name)}
              >
                <CircleHelp size={12} />
              </button>
            </div>
          ))}
        </div>
        <p className="field-hint">
          {t("三个子源共用一个总开关，但各自可以单独停用；停用 Sci-Hub 等价于关掉影子库兜底。")}
        </p>
        <p className="field-hint">
          {t("可选环境变量：ANNAS_ARCHIVE_SECRET_KEY（配置后自动走会员快速通道并排在 LibGen 之前）· LITMAN_LIBGEN_MIRRORS · LITMAN_ANNAS_MIRRORS")}
        </p>
      </div>

      <div className="settings-sources-layout">
      <div className="card">
        <div className="card-head">
          <span className="card-title">{t("来源")}</span>
          <span className="badge">{l1Sources.length}</span>
          <span className="spacer" />
          <span className="badge">{t("密钥仅存环境变量")}</span>
          <button
            className="icon-btn"
            title={t("刷新（含读取最新系统环境变量）")}
            onClick={() => void load(true)}
          >
            <RefreshCw size={14} />
          </button>
        </div>

        <div className="source-list">
          {l1Sources.map((entry) => (
            <div key={entry.name} className={`source-row${entry.enabled ? "" : " is-off"}`}>
              <button
                className={`switch${entry.enabled ? " is-on" : ""}`}
                title={
                  entry.last_resort
                    ? t("L2 影子库兜底开关：默认关闭，开启前必须先确认风险告知")
                    : `${entry.name}：${entry.enabled ? t("已启用") : t("已停用")}`
                }
                disabled={pending === entry.name}
                onClick={() => void toggle(entry)}
              >
                <span className="knob" />
              </button>
              <span
                className="source-name mono"
                title={sourceMeta(entry.name)?.description ?? entry.description}
              >
                {sourceMeta(entry.name)?.name ?? (entry.display_name || entry.name)}
              </span>
              <span className="badge tier">{entry.order_index}</span>
              <span className="badge">{t(KIND_LABEL[entry.kind] ?? entry.kind)}</span>
              {entry.last_resort ? (
                <button
                  className="badge warn as-btn"
                  title={t("查看影子库兜底说明")}
                  onClick={() => onOpenHelp("source:scihub")}
                >
                  <Lock size={10} /> {t("L2 最后备选")}
                </button>
              ) : null}
              {!entry.last_resort && entry.enabled && !entry.effective_enabled ? (
                needsInstitutionToken(entry) ? (
                  <button
                    className="badge warn as-btn"
                    title={t(INSTTOKEN_HINT)}
                    onClick={() => onOpenHelp("source:" + entry.name)}
                  >
                    <ShieldAlert size={10} /> {t("需机构 Token")}
                  </button>
                ) : (
                  <button
                    className="badge warn as-btn"
                    title={t("去帮助页看该源的密钥配置")}
                    onClick={() => onOpenHelp("source:" + entry.name)}
                  >
                    <ShieldAlert size={10} /> {t("缺密钥")}
                  </button>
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
                      title={t(envTitle(item))}
                    >
                      {item.name}
                      {item.present ? " ✓" : item.missing ? t(" 缺失") : ""}
                    </span>
                  );
                })}
              </span>
              <button
                className="icon-btn mini help-dot"
                title={t("查看该数据源配置")}
                onClick={() => onOpenHelp("source:" + entry.name)}
              >
                <CircleHelp size={12} />
              </button>
            </div>
          ))}
        </div>
        <p className="empty-note">
          {t("启用条件 = 开关打开且所需环境变量齐全；影子库由独立开关 enable_shadow_library_fallback 控制，默认关闭，开启前强制风险告知。")}
        </p>
      </div>

      <div className="card settings-sources-aside">
        <div className="card-head">
          <span className="card-title">{t("运行配置")}</span>
          <span className="spacer" />
          <button className="btn" disabled={!dirty} onClick={() => setDraft({})}>
            {t("撤销")}
          </button>
          <button className="btn primary" disabled={!dirty} onClick={() => void save()}>
            <Save size={13} /> {t("保存")}
          </button>
        </div>
        <div className="grid-2">
          <div>
            <div className="field">
              <span className="field-label">{t("流水线模式")}</span>
              <div className="seg">
                {MODES.map((mode) => (
                  <button
                    key={mode.id}
                    className={`seg-item${value("workflow_mode") === mode.id ? " is-active" : ""}`}
                    onClick={() => setDraft((current) => ({ ...current, workflow_mode: mode.id }))}
                  >
                    {t(mode.label)}
                  </button>
                ))}
              </div>
            </div>
            <label className="field">
              <span className="field-label">{t("查源并发")}</span>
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
            <span className="field-label">{t("代理地址")}</span>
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
              {t("留空跟随系统 · 不写凭证")}
              {runtime?.proxy_has_credentials ? t(" · 已脱敏") : ""}
            </span>
          </label>
        </div>
      </div>
      </div>
    </div>
  );
}
