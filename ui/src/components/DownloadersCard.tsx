import { Fragment, useCallback, useEffect, useMemo, useState } from "react";
import { Check, Download, Pencil, PlugZap, RefreshCw, Save, Trash2 } from "lucide-react";
import {
  api,
  ApiError,
  deleteDownloader,
  listDownloaders,
  setDefaultDownloader,
  testDownloader,
  upsertDownloader,
} from "../api";
import { useI18n } from "../i18n";
import type { DownloaderEntry, DownloadersView, UiSettings } from "../types";

interface Props {
  onNotice: (text: string) => void;
  onOpenHelp: (anchor: string) => void;
}

type AccelDraft = Partial<
  Pick<
    UiSettings,
    | "temp_max_mb"
    | "download_concurrency"
    | "download_segments"
    | "download_segment_min_mb"
    | "external_downloader_enabled"
    | "external_downloader_min_mb"
  >
>;

interface FormState {
  id: string;
  name: string;
  kind: "aria2_rpc" | "cli";
  endpoint: string;
  rpc_secret_env: string;
  executable: string;
  /** 每行一个参数；提交时按行切开。 */
  args: string;
}

const EMPTY_FORM: FormState = {
  id: "",
  name: "",
  kind: "aria2_rpc",
  endpoint: "http://127.0.0.1:16800/jsonrpc",
  rpc_secret_env: "",
  executable: "",
  args: "",
};

interface ProbeState {
  ok: boolean;
  text: string;
  /** 后端给的中文 `detail`（已脱敏，绝不含密钥值）。 */
  detail?: string;
  /** `E_DOWNLOADER_AUTH` 的排查分支：三选一。 */
  authHint?: string;
}

/**
 * V4.3.1-W43B：鉴权失败的三条排查路径。
 *
 * 后端的 `detail` 已经是一句完整的中文引导；这里再补一句"该动哪里"，因为
 * `detail` 说的是"出了什么事"，用户真正需要的是"下一步点哪里"。分支靠
 * `secret_env_configured` / `secret_env_present` 两个布尔判定——服务端只回布尔，
 * 密钥值永远不出现在响应里。
 */
function authGuidance(
  t: (text: string) => string,
  configured: boolean | undefined,
  present: boolean | undefined,
): string {
  if (configured === false) {
    return t("排查：点这一行的「编辑」，在「RPC 密钥所在的环境变量名」里填入变量名（如 MOTRIX_RPC_SECRET）后保存。");
  }
  if (present === false) {
    return t("排查：变量名填了但系统里读不到该变量。请在系统/用户环境变量中新建它并点击确定，然后重启本程序。");
  }
  return t("排查：密钥被 Motrix 拒绝。请核对两处密钥一致并保存重启 Motrix（下载器设置里的 RPC 密钥要与环境变量中的值相同）。");
}

function toForm(entry: DownloaderEntry): FormState {
  return {
    id: entry.id,
    name: entry.name,
    kind: entry.kind === "cli" ? "cli" : "aria2_rpc",
    endpoint: entry.endpoint ?? "",
    rpc_secret_env: entry.rpc_secret_env ?? "",
    executable: entry.executable ?? "",
    args: (entry.args ?? []).join("\n"),
  };
}

/**
 * V4.3-W40B：内置双层下载加速 + 外部下载器注册表。
 *
 * 两块各有一条**不可协商**的边界：
 *  1. RPC 密钥只填**环境变量名**（`rpc_secret_env`）。settings.json 是明文文件，
 *     密钥写进去就等于跟着便携目录一起泄露——服务端也会用形状校验把它拒掉。
 *  2. 外部下载器只负责"搬文件"。落盘之后仍然要过完整的 SHA-256 与 PDF 验真，
 *     含 API 密钥的受保护 TDM 源则**强制**走内置下载器（它们要带鉴权头）。
 */
export default function DownloadersCard({ onNotice, onOpenHelp }: Props) {
  const { t } = useI18n();
  const [view, setView] = useState<DownloadersView | null>(null);
  const [saved, setSaved] = useState<AccelDraft>({});
  const [draft, setDraft] = useState<AccelDraft>({});
  const [form, setForm] = useState<FormState | null>(null);
  const [busy, setBusy] = useState("");
  const [note, setNote] = useState("");
  const [error, setError] = useState("");
  const [tests, setTests] = useState<Record<string, ProbeState>>({});

  const load = useCallback(async () => {
    try {
      const [next, settings] = await Promise.all([
        listDownloaders(),
        api.get<{ ok: boolean; settings: UiSettings }>("/api/settings/ui"),
      ]);
      setView(next);
      setSaved({
        temp_max_mb: settings.settings.temp_max_mb ?? 1024,
        download_concurrency: settings.settings.download_concurrency ?? 3,
        download_segments: settings.settings.download_segments ?? 4,
        download_segment_min_mb: settings.settings.download_segment_min_mb ?? 4,
        external_downloader_enabled: settings.settings.external_downloader_enabled ?? false,
        external_downloader_min_mb: settings.settings.external_downloader_min_mb ?? 0,
      });
      setError("");
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : t("读取失败"));
    }
  }, [t]);

  useEffect(() => {
    void load();
  }, [load]);

  const value = <K extends keyof AccelDraft>(key: K): AccelDraft[K] | "" =>
    (draft[key] ?? saved[key] ?? "") as AccelDraft[K] | "";

  const set = <K extends keyof AccelDraft>(key: K, next: AccelDraft[K]) =>
    setDraft((current) => ({ ...current, [key]: next }));

  const dirty = Object.keys(draft).length > 0;

  const saveAccel = useCallback(async () => {
    if (!dirty) return;
    setBusy("accel");
    setError("");
    try {
      const body: Record<string, unknown> = { ...draft };
      const next = await api.patch<{ ok: boolean; settings: UiSettings }>(
        "/api/settings/ui",
        body,
      );
      setSaved({
        temp_max_mb: next.settings.temp_max_mb ?? 1024,
        download_concurrency: next.settings.download_concurrency ?? 3,
        download_segments: next.settings.download_segments ?? 4,
        download_segment_min_mb: next.settings.download_segment_min_mb ?? 4,
        external_downloader_enabled: next.settings.external_downloader_enabled ?? false,
        external_downloader_min_mb: next.settings.external_downloader_min_mb ?? 0,
      });
      setDraft({});
      onNotice(t("已保存"));
    } catch (caught) {
      setError(caught instanceof ApiError ? `${caught.code} · ${caught.message}` : t("保存失败"));
    } finally {
      setBusy("");
    }
  }, [dirty, draft, onNotice, t]);

  const submitForm = useCallback(async () => {
    if (!form) return;
    setBusy("form");
    setError("");
    setNote("");
    try {
      const next = await upsertDownloader({
        id: form.id.trim(),
        name: form.name.trim() || form.id.trim(),
        kind: form.kind,
        endpoint: form.kind === "aria2_rpc" ? form.endpoint.trim() : "",
        rpc_secret_env: form.kind === "aria2_rpc" ? form.rpc_secret_env.trim() : "",
        executable: form.kind === "cli" ? form.executable.trim() : "",
        args: form.kind === "cli"
          ? form.args.split("\n").map((line) => line.trim()).filter(Boolean)
          : [],
      });
      setView(next);
      setForm(null);
      onNotice(t("已保存"));
    } catch (caught) {
      setError(caught instanceof ApiError ? `${caught.code} · ${caught.message}` : t("保存失败"));
    } finally {
      setBusy("");
    }
  }, [form, onNotice, t]);

  const makeDefault = useCallback(
    async (id: string) => {
      setBusy(`default:${id}`);
      setError("");
      try {
        setView(await setDefaultDownloader(id));
        onNotice(t("已保存"));
      } catch (caught) {
        setError(caught instanceof ApiError ? `${caught.code} · ${caught.message}` : t("保存失败"));
      } finally {
        setBusy("");
      }
    },
    [onNotice, t],
  );

  const remove = useCallback(
    async (id: string) => {
      setBusy(`delete:${id}`);
      setError("");
      try {
        setView(await deleteDownloader(id));
        onNotice(t("已删除"));
      } catch (caught) {
        setError(caught instanceof ApiError ? `${caught.code} · ${caught.message}` : t("删除失败"));
      } finally {
        setBusy("");
      }
    },
    [onNotice, t],
  );

  const probe = useCallback(
    async (id: string) => {
      setBusy(`test:${id}`);
      setError("");
      try {
        const report = await testDownloader(id);
        setTests((current) => ({
          ...current,
          [id]: {
            ok: true,
            text: report.version
              ? `${t("连通正常")} · ${report.version}`
              : `${t("连通正常")}${report.executable ? ` · ${report.executable}` : ""}`,
          },
        }));
      } catch (caught) {
        /* 失败也是 HTTP 400：这里读的是 ApiError，不是返回值里的 ok。 */
        if (caught instanceof ApiError) {
          const isAuth = caught.code === "E_DOWNLOADER_AUTH";
          setTests((current) => ({
            ...current,
            [id]: {
              ok: false,
              text: `${t("测试失败")} · ${caught.code}`,
              /* 后端给的 `detail` 已是脱敏的中文引导，原样显示。 */
              detail: caught.message,
              authHint: isAuth
                ? authGuidance(t, caught.flag("secret_env_configured"),
                  caught.flag("secret_env_present"))
                : "",
            },
          }));
        } else {
          setTests((current) => ({ ...current, [id]: { ok: false, text: t("测试失败") } }));
        }
      } finally {
        setBusy("");
      }
    },
    [t],
  );

  const downloaders = useMemo(() => view?.downloaders ?? [], [view]);
  /**
   * 启停态的**唯一**来源。
   *
   * 之前顶部开关读 `/api/settings/ui` 的草稿，底部摘要读 `/api/downloaders` 的
   * `enabled`——两路数据，于是"顶部已开启、底部写未启用"这种自相矛盾会出现。
   * 现在两处都读同一个派生值；开关有未保存改动时，摘要会明说"未保存"。
   */
  const enabled = value("external_downloader_enabled") === true;
  const enabledUnsaved = "external_downloader_enabled" in draft;

  return (
    <div className="card downloaders-card">
      <div className="card-head">
        <span className="card-title">{t("下载加速与外部下载器")}</span>
        <span className="spacer" />
        <button
          className="icon-btn mini"
          title={t("刷新")}
          disabled={busy !== ""}
          onClick={() => void load()}
        >
          <RefreshCw size={12} />
        </button>
        <button
          className="icon-btn mini"
          title={t("查看教程")}
          onClick={() => onOpenHelp("download-accel")}
        >
          <PlugZap size={12} />
        </button>
      </div>

      {error ? <p className="field-hint is-warn">{error}</p> : null}

      {/* ------------------------------------------------ 内置加速与配额 ---- */}
      <h3 className="dl-h">{t("内置下载加速与配额")}</h3>
      <div className="dl-grid">
        <label className="field">
          <span className="field-label">{t("临时目录配额（MiB）")}</span>
          <input
            className="input number"
            inputMode="numeric"
            value={String(value("temp_max_mb"))}
            onChange={(event) => set("temp_max_mb", Number(event.target.value) || 0)}
          />
          <span className="field-hint">
            {t("64 – 65536 · 超出时 Stage-2 会暂停并留下断点")}
          </span>
        </label>
        <label className="field">
          <span className="field-label">{t("跨主机并发数")}</span>
          <input
            className="input number"
            inputMode="numeric"
            value={String(value("download_concurrency"))}
            onChange={(event) => set("download_concurrency", Number(event.target.value) || 0)}
          />
          <span className="field-hint">
            {t("1 – 6 · 同域名自动串行并保持礼貌间隔")}
          </span>
        </label>
        <label className="field">
          <span className="field-label">{t("单文件 Range 分片数")}</span>
          <input
            className="input number"
            inputMode="numeric"
            value={String(value("download_segments"))}
            onChange={(event) => set("download_segments", Number(event.target.value) || 0)}
          />
          <span className="field-hint">{t("1 – 8 · 小文件不分片")}</span>
        </label>
        <label className="field">
          <span className="field-label">{t("启用分片的最小体积（MB）")}</span>
          <input
            className="input number"
            inputMode="numeric"
            value={String(value("download_segment_min_mb"))}
            onChange={(event) =>
              set("download_segment_min_mb", Number(event.target.value) || 0)}
          />
          <span className="field-hint">{t("1 – 100 · 小于它一律单流")}</span>
        </label>
      </div>

      <div className="field-row">
        <button
          className="btn primary"
          disabled={!dirty || busy !== ""}
          onClick={() => void saveAccel()}
        >
          <Save size={13} /> {t("保存加速设置")}
        </button>
        <button className="btn" disabled={!dirty} onClick={() => setDraft({})}>
          {t("撤销")}
        </button>
      </div>

      {/* ------------------------------------------------ 外部下载器注册表 ---- */}
      <h3 className="dl-h">{t("外部下载器")}</h3>
      <div className="field">
        <span className="field-label">{t("启用外部下载器")}</span>
        <div className="field-row">
          <button
            className={`switch${enabled ? " is-on" : ""}`}
            role="switch"
            aria-checked={enabled}
            onClick={() => set("external_downloader_enabled", !enabled)}
          >
            <span className="knob" />
          </button>
          <span className="hint-inline">
            {enabled ? t("已开启") : t("已关闭")}
          </span>
          {enabledUnsaved ? (
            <span className="hint-inline err">{t("未保存")}</span>
          ) : null}
          <span className="spacer" />
          <span className="field-label">{t("委托的最小体积（MB）")}</span>
          <input
            className="input number"
            inputMode="numeric"
            value={String(value("external_downloader_min_mb"))}
            onChange={(event) =>
              set("external_downloader_min_mb", Number(event.target.value) || 0)}
          />
        </div>
        <span className="field-hint">
          {t("0 表示所有无密钥直链都交给外部下载器；含 API 密钥的受保护 TDM 源强制走内置下载器")}
        </span>
        <span className="field-hint">
          {t("外部落盘后仍要过完整的 SHA-256 与 PDF 验真才会归档")}
        </span>
      </div>

      <div className="dl-list">
        {downloaders.map((entry) => {
          const probeNote = tests[entry.id];
          return (
            <Fragment key={entry.id}>
            <div className={`dl-row${entry.is_default ? " is-default" : ""}`}>
              <span className="dl-name">{entry.name}</span>
              <span className="badge mono">{entry.kind}</span>
              {entry.builtin ? <span className="badge">{t("内置预设")}</span> : null}
              <span className={`badge ${entry.detected ? "ok" : "warn"}`}>
                {entry.detected ? t("本机可用") : t("未探测到")}
              </span>
              {entry.is_default ? <span className="badge accent">{t("默认")}</span> : null}
              {entry.kind === "aria2_rpc" ? (
                <span className="mono ellip dl-endpoint" title={entry.endpoint}>
                  {entry.endpoint}
                </span>
              ) : (
                <span
                  className="mono ellip dl-endpoint"
                  title={entry.resolved_executable || entry.executable || ""}
                >
                  {entry.resolved_executable || entry.executable || "—"}
                </span>
              )}
              <span className="spacer" />
              {probeNote ? (
                <span className={`hint-inline${probeNote.ok ? "" : " err"}`}>
                  {probeNote.text}
                </span>
              ) : null}
              <button
                className="btn tiny"
                disabled={busy !== "" || entry.is_default || !entry.enabled}
                onClick={() => void makeDefault(entry.id)}
              >
                <Check size={11} /> {t("设为默认")}
              </button>
              <button
                className="btn tiny"
                disabled={busy !== ""}
                onClick={() => void probe(entry.id)}
              >
                {t("测试连接")}
              </button>
              <button className="btn tiny" onClick={() => setForm(toForm(entry))}>
                <Pencil size={11} /> {t("编辑")}
              </button>
              {entry.builtin ? null : (
                <button
                  className="btn tiny subtle"
                  disabled={busy !== ""}
                  title={t("删除这个自定义下载器")}
                  onClick={() => void remove(entry.id)}
                >
                  <Trash2 size={11} /> {t("删除")}
                </button>
              )}
            </div>
            {probeNote && (probeNote.detail || probeNote.authHint) ? (
              <div className="dl-diag">
                {probeNote.detail ? (
                  <span className="dl-diag-line">{probeNote.detail}</span>
                ) : null}
                {probeNote.authHint ? (
                  <span className="dl-diag-line">{probeNote.authHint}</span>
                ) : null}
              </div>
            ) : null}
            </Fragment>
          );
        })}
      </div>

      {form ? (
        <div className="dl-form">
          <div className="field-row">
            <span className="card-title">{t("下载器名称")}</span>
            <span className="spacer" />
            <button className="btn tiny subtle" onClick={() => setForm(null)}>
              {t("取消")}
            </button>
          </div>
          <div className="dl-grid">
            <label className="field">
              <span className="field-label">{t("标识")}</span>
              <input
                className="input mono"
                value={form.id}
                spellCheck={false}
                onChange={(event) => setForm({ ...form, id: event.target.value })}
              />
            </label>
            <label className="field">
              <span className="field-label">{t("显示名称")}</span>
              <input
                className="input"
                value={form.name}
                onChange={(event) => setForm({ ...form, name: event.target.value })}
              />
            </label>
            <div className="field">
              <span className="field-label">{t("协议类型")}</span>
              <div className="seg">
                {(["aria2_rpc", "cli"] as const).map((kind) => (
                  <button
                    key={kind}
                    className={`seg-item${form.kind === kind ? " is-active" : ""}`}
                    onClick={() => setForm({ ...form, kind })}
                  >
                    {kind}
                  </button>
                ))}
              </div>
            </div>
          </div>
          {form.kind === "aria2_rpc" ? (
            <div className="dl-grid">
              <label className="field">
                <span className="field-label">{t("RPC 地址（仅回环）")}</span>
                <input
                  className="input mono"
                  value={form.endpoint}
                  spellCheck={false}
                  onChange={(event) => setForm({ ...form, endpoint: event.target.value })}
                />
                <span className="field-hint">
                  {t("仅允许 http://127.0.0.1:16800/jsonrpc 这类本机回环地址")}
                </span>
              </label>
              <label className="field">
                <span className="field-label">{t("RPC 密钥所在的环境变量名")}</span>
                <input
                  className="input mono"
                  value={form.rpc_secret_env}
                  spellCheck={false}
                  onChange={(event) => setForm({ ...form, rpc_secret_env: event.target.value })}
                />
                <span className="field-hint">
                  {t("只填环境变量名（如 MOTRIX_RPC_SECRET），绝不填写密钥本身")}
                </span>
              </label>
            </div>
          ) : (
            <div className="dl-grid">
              <label className="field">
                <span className="field-label">{t("可执行文件路径")}</span>
                <input
                  className="input mono"
                  value={form.executable}
                  spellCheck={false}
                  onChange={(event) => setForm({ ...form, executable: event.target.value })}
                />
              </label>
              <label className="field">
                <span className="field-label">{t("参数模板（每行一个）")}</span>
                <textarea
                  className="input mono dl-args"
                  rows={4}
                  value={form.args}
                  spellCheck={false}
                  onChange={(event) => setForm({ ...form, args: event.target.value })}
                />
                <span className="field-hint">
                  {t("支持 {url} {dir} {filename} 占位符")}
                </span>
              </label>
            </div>
          )}
          <div className="field-row">
            <button
              className="btn primary"
              disabled={busy !== "" || !form.id.trim()}
              onClick={() => void submitForm()}
            >
              <Download size={13} /> {t("保存下载器")}
            </button>
            {note ? <span className="hint-inline">{note}</span> : null}
          </div>
        </div>
      ) : (
        <div className="field-row">
          <button className="btn" onClick={() => setForm({ ...EMPTY_FORM })}>
            {t("新增自定义下载器")}
          </button>
        </div>
      )}

      {/* 启停摘要与顶部开关同源（`enabled`），不再读 `/api/downloaders` 的另一路。 */}
      <div className="field-row">
        <span className={`hint-inline${enabled ? "" : " err"}`}>
          {enabled ? t("外部下载器已启用") : t("外部下载器未启用")}
        </span>
        {enabledUnsaved ? (
          <span className="hint-inline err">{t("改动尚未保存，点「保存加速设置」后生效")}</span>
        ) : null}
      </div>

      {/* V4.3.1-W43B：浏览器拓展的边界，说清楚才不会两边互相打架。 */}
      <p className="field-hint is-warn dl-ext-note">
        {t("Stage-2 通过本机 JSON-RPC / CLI 直连 Motrix、Ghost Downloader 或 IDM，无需在浏览器安装任何拓展；Stage-3 使用的校园网 Chrome（:9333）请勿安装下载器接管拓展，否则浏览器下载会被外部下载器截走，无法落入 staging_browser/ 完成自动校验归档。")}
      </p>
    </div>
  );
}
