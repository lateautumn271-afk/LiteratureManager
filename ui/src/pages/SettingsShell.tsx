import { Suspense, lazy, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  ArrowLeft,
  Bell,
  CircleHelp,
  KeyRound,
  Palette,
  Play,
  RefreshCw,
  Save,
  SlidersHorizontal,
  Wand2,
} from "lucide-react";
import { api, ApiError } from "../api";
import AgentsCard from "../components/AgentsCard";
import DownloadersCard from "../components/DownloadersCard";
import McpCard from "../components/McpCard";
import { useI18n } from "../i18n";
import SettingsSources from "./SettingsSources";
import ThemePage from "./ThemePage";
/* V4.3.1-W45B：帮助页只在用户点进「帮助」时才需要，懒加载把它挪出设置页的同步包。 */
const LazyHelpPage = lazy(() => import("./HelpPage"));

import type {
  DiagnosticsPayload,
  GrobidStatus,
  ZoteroStatusPayload,
  Health,
  SettingsSection,
  ThemesPayload,
  UiSettings,
} from "../types";

interface Props {
  section: SettingsSection;
  /** 帮助页要定位的锚点（来自任意页面的 `?` 按钮）。 */
  targetAnchor?: string;
  onOpenHelp: (anchor: string) => void;
  onSection: (section: SettingsSection) => void;
  onClose: () => void;
  themes: ThemesPayload | null;
  systemDark: boolean;
  settings: UiSettings | null;
  health: Health | null;
  busy: boolean;
  onSelectTheme: (id: string) => void;
  onReloadThemes: () => void;
  onTemplate: () => void;
  onOpenDir: () => void;
  onSave: (patch: Partial<UiSettings>) => void;
  onNotice: (text: string) => void;
  onBusy: (busy: boolean) => void;
}

// 建议路径占位：绝不出现任何开发机盘符，只有便携结构的通用写法。
const PORTABLE_CLI_HINT = "<PortableRoot>\\tools\\CodeBuddyCLI\\bin\\codebuddy.ps1";
const PORTABLE_CAMPUS_HINT = "<PortableRoot>\\tools\\CodeBuddyCLI\\campus-lit";
const PORTABLE_DATA_HINT = "<PortableRoot>\\tools\\CodeBuddyCLI\\data";

const SECTIONS: Array<{ id: SettingsSection; label: string; icon: typeof Palette }> = [
  { id: "appearance", label: "外观", icon: Palette },
  { id: "general", label: "常规与终端", icon: SlidersHorizontal },
  { id: "sources", label: "数据源与密钥", icon: KeyRound },
  { id: "help", label: "帮助与关于", icon: CircleHelp },
];

export default function SettingsShell(props: Props) {
  const {
    section, targetAnchor, onOpenHelp, onSection, onClose, themes, systemDark,
    settings, health, busy, onSelectTheme, onReloadThemes, onTemplate, onOpenDir,
    onSave, onNotice, onBusy,
  } = props;
  const { t, lang } = useI18n();

  const [draft, setDraft] = useState<Partial<UiSettings>>({});
  const [notifyBusy, setNotifyBusy] = useState(false);
  const [notifyStatus, setNotifyStatus] = useState("");
  // 常规设置自己的保存反馈：绝不借用 App 的全局 status，否则「归档 1 篇…」
  // 这类操作日志会串到设置顶栏（Wave 4 修的串台 Bug）。
  const [saveNote, setSaveNote] = useState<"idle" | "saved" | "failed">("idle");
  const [diagnostics, setDiagnostics] = useState<DiagnosticsPayload | null>(null);
  const [probeNote, setProbeNote] = useState("");

  /* V3.1 Wave 8：GROBID 的实时状态。服务默认关着，所以卡片一进来就先探一次，
     用户不用点任何按钮就知道"在不在"。 */
  const [grobid, setGrobid] = useState<GrobidStatus | null>(null);
  const [grobidBusy, setGrobidBusy] = useState(false);
  const [grobidNote, setGrobidNote] = useState("");

  /* V3.3 Wave 17：Zotero 只读联动。卡片进来先探一次，用户不必点按钮就知道
     装没装、在哪、附件根目录对不对齐；所有结论都来自只读探测。 */
  const [zotero, setZotero] = useState<ZoteroStatusPayload | null>(null);
  const [zoteroBusy, setZoteroBusy] = useState(false);
  const [zoteroNote, setZoteroNote] = useState("");
  const [zoteroLaunching, setZoteroLaunching] = useState(false);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onClose();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const value = <K extends keyof UiSettings>(key: K): UiSettings[K] | "" =>
    (draft[key] ?? settings?.[key] ?? "") as UiSettings[K] | "";

  const set = <K extends keyof UiSettings>(key: K, next: UiSettings[K]) =>
    setDraft((current) => ({ ...current, [key]: next }));

  const loadDiagnostics = async (): Promise<DiagnosticsPayload | null> => {
    try {
      const payload = await api.get<DiagnosticsPayload>("/api/diagnostics");
      setDiagnostics(payload);
      return payload;
    } catch {
      return null;
    }
  };

  const loadZotero = useCallback(async () => {
    setZoteroBusy(true);
    try {
      setZotero(await api.zoteroStatus());
      setZoteroNote("");
    } catch (caught) {
      setZotero(null);
      setZoteroNote(
        caught instanceof ApiError
          ? `${caught.code} ${caught.message}`
          : t("未检测到 Zotero"),
      );
    } finally {
      setZoteroBusy(false);
    }
  }, [t]);

  useEffect(() => {
    void loadZotero();
  }, [loadZotero]);

  const launchZotero = useCallback(async () => {
    setZoteroLaunching(true);
    try {
      const result = await api.zoteroLaunch();
      setZoteroNote(result.already_running ? t("Zotero 已在运行") : t("已请求启动 Zotero"));
      // 起来之后状态会变（running / local API），所以立刻重探一次。
      window.setTimeout(() => void loadZotero(), 1500);
    } catch (caught) {
      setZoteroNote(
        caught instanceof ApiError
          ? `${caught.code} ${caught.message}`
          : t("未检测到 Zotero"),
      );
    } finally {
      setZoteroLaunching(false);
    }
  }, [loadZotero, t]);

  const loadGrobid = async (): Promise<GrobidStatus | null> => {
    try {
      const next = await api.get<GrobidStatus>("/api/grobid/status");
      setGrobid(next);
      return next;
    } catch {
      return null;
    }
  };

  useEffect(() => {
    void loadDiagnostics();
    void loadGrobid();
  }, []);

  /**
   * 启动读的是**磁盘上的**设置：刚改完还没保存的路径，服务端根本不知道。
   * 所以按钮在 dirty 时禁用，而不是让人点了才看到 E_GROBID_NO_CMD。
   */
  const startGrobid = async () => {
    setGrobidBusy(true);
    setGrobidNote("");
    try {
      const next = await api.post<GrobidStatus>("/api/grobid/start", {});
      setGrobid(next);
      setGrobidNote(
        next.already_running
          ? t("GROBID 已经在运行")
          : t("已在后台启动，稍等一下再点「检测」"),
      );
    } catch (exc) {
      setGrobidNote(
        exc instanceof ApiError ? `${exc.code} · ${exc.message}` : String(exc),
      );
    } finally {
      setGrobidBusy(false);
    }
  };

  /** 只填空白项：用户手填过的非空值一律不覆盖。 */
  const fillSuggested = async () => {
    setProbeNote("");
    const payload = await loadDiagnostics();
    if (!payload) {
      setProbeNote(t("读取失败"));
      return;
    }
    const suggestedPaths = payload.suggested_paths;
    const current = (key: keyof UiSettings) =>
      String(draft[key] ?? settings?.[key] ?? "").trim();
    const patch: Partial<UiSettings> = {};
    if (!current("codebuddy_cli_path")) {
      patch.codebuddy_cli_path = suggestedPaths.codebuddy_cli_path;
    }
    if (!current("campus_lit_dir")) patch.campus_lit_dir = suggestedPaths.campus_lit_dir;
    if (!current("codebuddy_config_dir")) {
      patch.codebuddy_config_dir = suggestedPaths.codebuddy_config_dir;
    }
    if (!Object.keys(patch).length) {
      setProbeNote(t("自动探测只填空白项，不会覆盖你已填的内容"));
      return;
    }
    setDraft((now) => ({ ...now, ...patch }));
    onSave(patch);
    setSaveNote("saved");
    setProbeNote(suggestedPaths.detected_from_system
      ? t("已探测系统安装的 CodeBuddy")
      : t("未探测到 CodeBuddy，已填入便携建议结构"));
  };

  /** 语言切换立即生效并落盘，像切主题一样不再要求点「保存」。 */
  const changeLanguage = (next: UiSettings["ui_language"]) => {
    onSave({ ui_language: next });
    setSaveNote("saved");
    setDraft((current) => {
      const rest = { ...current };
      delete rest.ui_language;
      return rest;
    });
  };

  const testNotify = async () => {
    setNotifyBusy(true);
    setNotifyStatus("");
    try {
      await api.post("/api/stage3/notify", {
        title: t("需要人工处理 · Wiley（测试）"),
        message: t("Wiley 弹出了人机验证，是否回到页面完成验证？"),
        kind: "human_action",
        language: lang,
      });
      setNotifyStatus(t("已发送，请看右下角"));
    } catch {
      setNotifyStatus(t("发送失败"));
    } finally {
      setNotifyBusy(false);
      window.setTimeout(() => setNotifyStatus(""), 5000);
    }
  };

  const suggested = diagnostics?.suggested_paths ?? null;
  // 外观改动必须"立刻看到、稍后保存"：拖取色器时不能整页转圈。
  const appearance = useRef<Partial<UiSettings>>({});
  const appearanceTimer = useRef(0);
  const applyAppearance = (patch: Partial<UiSettings>) => {
    appearance.current = { ...appearance.current, ...patch };
    setDraft((prev) => ({ ...prev, ...patch }));
    window.clearTimeout(appearanceTimer.current);
    appearanceTimer.current = window.setTimeout(() => {
      onSave(appearance.current);
      appearance.current = {};
    }, 400);
  };

  const dirty = Object.keys(draft).length > 0;
  /* V4.4-W37B：知网间隔的本地校验——服务端也会拦（E_CONFIG_CNKI_DELAY），
     但让用户在输入时就知道"2–60 秒且 max ≥ min"，比等一次 400 好。 */
  const cnkiDelayMin = Number(value("cnki_delay_min") || 3);
  const cnkiDelayMax = Number(value("cnki_delay_max") || 6);
  const cnkiDelayInvalid = !(
    cnkiDelayMin >= 2 && cnkiDelayMin <= 60
    && cnkiDelayMax >= 2 && cnkiDelayMax <= 60
    && cnkiDelayMax >= cnkiDelayMin
  );
  /* V4.0-W26：音量是唯一一个"0 也合法"的数值偏好，所以不能写 `|| 0.35`——
     那会把用户拖到 0% 的选择悄悄改回 35%。 */
  const rawVolume = value("ui_sound_volume");
  const soundVolume = typeof rawVolume === "number" ? rawVolume : 0.35;
  const title = useMemo(
    () => t(SECTIONS.find((item) => item.id === section)?.label ?? "设置"),
    [section, t],
  );

  return (
    <div className="settings-shell" role="dialog" aria-label={t("设置")}>
      <aside className="nav settings-nav">
        <div className="nav-head">
          <button className="nav-back" title={t("返回 (Esc)")} onClick={onClose}>
            <ArrowLeft size={15} />
          </button>
          <span className="nav-wordmark">{t("设置")}</span>
        </div>
        <div className="nav-items">
          {SECTIONS.map((item) => {
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                className={`nav-item${section === item.id ? " is-active" : ""}`}
                onClick={() => onSection(item.id)}
                title={t(item.label)}
              >
                <Icon size={16} />
                <span className="nav-label">{t(item.label)}</span>
              </button>
            );
          })}
        </div>
        <div className="nav-foot">
          <span className={`dot ${health?.db_locked ? "warn" : "ok"}`} />
          <span className="nav-foot-text">{health?.version ?? "—"}</span>
        </div>
      </aside>

      <div className="settings-body">
        <header className="topbar settings-topbar">
          <span className="topbar-title">{title}</span>
          <span className="spacer" />
          {section === "general" ? (
            <>
              <span className={`dot ${dirty || saveNote === "failed" ? "warn" : "ok"}`} />
              <span className="hint-inline">
                {dirty
                  ? t("未保存")
                  : saveNote === "failed"
                    ? t("保存失败")
                    : saveNote === "saved"
                      ? t("已保存")
                      : t("已同步")}
              </span>
              <button className="btn" disabled={!dirty} onClick={() => setDraft({})}>
                {t("撤销")}
              </button>
              <button
                className="btn primary"
                disabled={busy || !dirty}
                onClick={() => {
                  onSave(draft);
                  setDraft({});
                  setSaveNote("saved");
                  window.setTimeout(() => setSaveNote("idle"), 4000);
                }}
              >
                <Save size={13} /> {t("保存")}
              </button>
            </>
          ) : null}
        </header>

        <div className="settings-content">
          {section === "appearance" ? (
            <ThemePage
              payload={themes}
              systemDark={systemDark}
              busy={busy}
              prefs={{
                ui_contrast: (value("ui_contrast") || "default") as UiSettings["ui_contrast"],
                ui_font_family: (value("ui_font_family") || "system") as UiSettings["ui_font_family"],
                ui_font_size: Number(value("ui_font_size") || 14),
                ui_theme_overrides: (draft.ui_theme_overrides
                  ?? settings?.ui_theme_overrides ?? {}),
                // V4.0-W26：动效与微交互音效。外观面板负责这三件套，落盘走同一条
                // `applyAppearance` 防抖通道（拖动滑块时不能整页转圈）。
                ui_sound_enabled: value("ui_sound_enabled") !== false,
                ui_sound_volume: soundVolume,
                ui_motion: (value("ui_motion") || "full") as UiSettings["ui_motion"],
              }}
              onPrefs={applyAppearance}
              onSelect={onSelectTheme}
              onReload={onReloadThemes}
              onTemplate={onTemplate}
              onOpenDir={onOpenDir}
            />
          ) : null}

          {section === "general" ? (
            <div className="page">
              <div className="settings-grid">
                <div className="card">
                  <div className="card-head">
                    <span className="card-title">{t("界面语言")}</span>
                  </div>
                  <div className="seg">
                    {(["auto", "zh-CN", "en"] as const).map((option) => (
                      <button
                        key={option}
                        className={`seg-item${
                          (value("ui_language") || "auto") === option ? " is-active" : ""
                        }`}
                        onClick={() => changeLanguage(option)}
                      >
                        {option === "auto" ? t("跟随系统")
                          : option === "zh-CN" ? t("简体中文") : t("English")}
                      </button>
                    ))}
                  </div>
                  <span className="field-hint">
                    {t("切换后立即生效并自动保存；跟随系统会按浏览器语言选择")}
                  </span>
                </div>

                <div className="card">
                  <div className="card-head">
                    <span className="card-title">CodeBuddy</span>
                    <span className="spacer" />
                    <button
                      className="icon-btn mini"
                      title={t("自动探测")}
                      onClick={() => void fillSuggested()}
                    >
                      <Wand2 size={12} />
                    </button>
                    <button
                      className="icon-btn mini"
                      title={t("查看教程")}
                      onClick={() => onOpenHelp("codebuddy-setup")}
                    >
                      <CircleHelp size={12} />
                    </button>
                  </div>
                  <label className="field">
                    <span className="field-label">{t("CLI 路径")}</span>
                    <input
                      className="input mono"
                      value={String(value("codebuddy_cli_path"))}
                      placeholder={suggested?.codebuddy_cli_path ?? PORTABLE_CLI_HINT}
                      onChange={(event) => set("codebuddy_cli_path", event.target.value)}
                      spellCheck={false}
                    />
                  </label>
                  <label className="field">
                    <span className="field-label">{t("campus-lit 目录")}</span>
                    <input
                      className="input mono"
                      value={String(value("campus_lit_dir"))}
                      placeholder={suggested?.campus_lit_dir ?? PORTABLE_CAMPUS_HINT}
                      onChange={(event) => set("campus_lit_dir", event.target.value)}
                      spellCheck={false}
                    />
                  </label>
                  <label className="field">
                    <span className="field-label">{t("配置目录")}</span>
                    <input
                      className="input mono"
                      value={String(value("codebuddy_config_dir"))}
                      placeholder={suggested?.codebuddy_config_dir ?? PORTABLE_DATA_HINT}
                      onChange={(event) => set("codebuddy_config_dir", event.target.value)}
                      spellCheck={false}
                    />
                  </label>
                  {probeNote ? <span className="field-hint">{probeNote}</span> : null}
                </div>

                <div className="card">
                  <div className="card-head">
                    <span className="card-title">{t("终端")}</span>
                    <span className="spacer" />
                    <button
                      className="icon-btn mini"
                      title={t("查看教程")}
                      onClick={() => onOpenHelp("terminal-chrome")}
                    >
                      <CircleHelp size={12} />
                    </button>
                  </div>
                  <div className="field">
                    <span className="field-label">{t("停靠位置")}</span>
                    <div className="seg">
                      <button
                        className={`seg-item${value("ui_terminal_dock") === "bottom" ? " is-active" : ""}`}
                        onClick={() => set("ui_terminal_dock", "bottom")}
                      >
                        {t("底部")}
                      </button>
                      <button
                        className={`seg-item${value("ui_terminal_dock") === "right" ? " is-active" : ""}`}
                        onClick={() => set("ui_terminal_dock", "right")}
                      >
                        {t("右侧")}
                      </button>
                    </div>
                  </div>
                  <label className="field">
                    <span className="field-label">{t("Chrome 调试端口")}</span>
                    <input
                      className="input number"
                      inputMode="numeric"
                      value={String(value("campus_chrome_port"))}
                      onChange={(event) =>
                        set("campus_chrome_port", Number(event.target.value) || 0)
                      }
                    />
                    <span className="field-hint">1024 – 65535 · {t("仅本机")}</span>
                  </label>

                  <div className="field">
                    <span className="field-label">{t("知网 CDP 防风控间隔（秒）")}</span>
                    <div className="field-row">
                      <input
                        className="input number"
                        inputMode="decimal"
                        value={String(value("cnki_delay_min") || 3)}
                        onChange={(event) =>
                          set("cnki_delay_min", Number(event.target.value))
                        }
                      />
                      <span className="hint-inline">–</span>
                      <input
                        className="input number"
                        inputMode="decimal"
                        value={String(value("cnki_delay_max") || 6)}
                        onChange={(event) =>
                          set("cnki_delay_max", Number(event.target.value))
                        }
                      />
                    </div>
                    <span className={`field-hint${cnkiDelayInvalid ? " is-warn" : ""}`}>
                      {cnkiDelayInvalid
                        ? t("间隔必须在 2–60 秒之间，且最大值不小于最小值")
                        : t("单标签页串行随机等待，降低知网频次风控")}
                    </span>
                  </div>

                  <div className="field">
                    <span className="field-label">{t("Stage-3 桌面提醒")}</span>
                    <div className="field-row">
                      <button
                        className={`switch${
                          value("ui_stage3_notifications") !== false ? " is-on" : ""
                        }`}
                        role="switch"
                        aria-checked={value("ui_stage3_notifications") !== false}
                        title={t("需要人工处理时在 Windows 右下角弹提醒")}
                        onClick={() =>
                          set(
                            "ui_stage3_notifications",
                            value("ui_stage3_notifications") === false,
                          )
                        }
                      >
                        <span className="knob" />
                      </button>
                      <span className="hint-inline">
                        {value("ui_stage3_notifications") !== false ? t("已开启") : t("已关闭")}
                      </span>
                      <span className="spacer" />
                      <button
                        className="btn"
                        disabled={notifyBusy}
                        onClick={() => void testNotify()}
                      >
                        <Bell size={13} /> {t("测试提醒")}
                      </button>
                      {notifyStatus ? (
                        <span className="hint-inline">{notifyStatus}</span>
                      ) : null}
                    </div>
                    <span className="field-hint">
                      {t("需要登录或人机验证时会自动跳过该出版商，并在右下角提醒（不会抢焦点）")}
                    </span>
                  </div>
                </div>

                {/* V3.3 Wave 17：Zotero 只读联动。这里只有「看得见」与「读得到」：
                    不复制 zotero.sqlite 到界面、不写 prefs.js、不改任何 Zotero 设置。 */}
                <div className="card">
                  <div className="card-head">
                    <span className="card-title">{t("Zotero 联动")}</span>
                    <span className="spacer" />
                    <span
                      className={`dot ${
                        !zotero ? "" : zotero.installed ? "ok" : "warn"
                      }`}
                      title={zotero?.exe_path || undefined}
                    />
                    <span className="hint-inline">
                      {!zotero
                        ? t("检测中…")
                        : zotero.installed
                          ? `${t("已安装")} ${zotero.version || ""}`.trim()
                          : t("未检测到 Zotero")}
                    </span>
                    <button
                      className="icon-btn mini"
                      title={dirty ? t("先保存设置再检测") : t("重新探测")}
                      disabled={zoteroBusy || dirty}
                      onClick={() => void loadZotero()}
                    >
                      <RefreshCw size={12} />
                    </button>
                    <button
                      className="icon-btn mini"
                      title={t("查看 Zotero 联动说明")}
                      onClick={() => onOpenHelp("zotero-setup")}
                    >
                      <CircleHelp size={12} />
                    </button>
                  </div>

                  <dl className="detail">
                    <dt>{t("安装路径")}</dt>
                    <dd className="mono ellip" title={zotero?.exe_path || ""}>
                      {zotero?.exe_path || "—"}
                    </dd>
                    <dt>{t("数据目录")}</dt>
                    <dd className="mono ellip" title={zotero?.data_dir || ""}>
                      {zotero?.data_dir || "—"}
                    </dd>
                    <dt>{t("数据库")}</dt>
                    <dd className="mono">
                      {zotero?.sqlite_exists ? t("已启用") : "—"}
                    </dd>
                    <dt>{t("运行中")}</dt>
                    <dd>
                      {zotero?.running ? t("运行中") : t("未运行")}
                      {zotero?.local_api_enabled
                        ? ` · ${t("Local API")} ${t("已启用")}`
                        : ""}
                    </dd>
                    <dt>{t("链接附件根目录")}</dt>
                    <dd className="mono ellip" title={zotero?.base_attachment_path || ""}>
                      {zotero?.base_attachment_path || t("未配置")}
                    </dd>
                  </dl>

                  {zotero?.alignment ? (
                    <p className="field-hint">
                      <span
                        className={`badge ${
                          zotero.alignment.aligned === true
                            ? "ok"
                            : zotero.alignment.aligned === false
                              ? "warn"
                              : ""
                        }`}
                      >
                        {zotero.alignment.aligned === true
                          ? t("对齐")
                          : zotero.alignment.aligned === false
                            ? t("未对齐")
                            : t("未配置")}
                      </span>{" "}
                      {zotero.alignment.message}
                    </p>
                  ) : null}

                  {zotero?.addons?.length ? (
                    <p className="field-hint">
                      {t("插件")}：{zotero.addons.map((item) => item.name).join(" · ")}
                    </p>
                  ) : null}

                  <label className="field">
                    <span className="field-label">{t("手动指定安装路径")}</span>
                    <input
                      className="input mono"
                      value={String(value("zotero_exe_path"))}
                      placeholder="<PortableRoot>\tools\Zotero\zotero.exe"
                      spellCheck={false}
                      onChange={(event) => set("zotero_exe_path", event.target.value)}
                    />
                  </label>
                  <label className="field">
                    <span className="field-label">{t("手动指定数据目录")}</span>
                    <input
                      className="input mono"
                      value={String(value("zotero_data_dir"))}
                      placeholder="<Drive>:\Zotero"
                      spellCheck={false}
                      onChange={(event) => set("zotero_data_dir", event.target.value)}
                    />
                    <span className="field-hint">
                      {t("留空 = 自动探测。程序只读 zotero.sqlite，绝不写它")}
                    </span>
                  </label>

                  <div className="field-row">
                    <button
                      className="btn"
                      disabled={zoteroLaunching || !zotero?.installed || zotero?.running}
                      onClick={() => void launchZotero()}
                    >
                      <Play size={13} /> {t("一键启动 Zotero")}
                    </button>
                    <button
                      className="btn subtle"
                      disabled={zoteroBusy || dirty}
                      onClick={() => void loadZotero()}
                    >
                      <RefreshCw size={13} /> {t("重新探测")}
                    </button>
                    <span className="spacer" />
                    {zoteroNote ? <span className="hint-inline">{zoteroNote}</span> : null}
                  </div>
                  <span className="field-hint">
                    {t("只体检，不修改 Zotero 配置")}
                  </span>
                </div>

                {/* V3.1 Wave 8：GROBID 不只是一个地址——用户在界面上要能看见它
                    在不在、能不能一键拉起来，否则「可选外挂」就变成了「靠猜」。 */}
                <div className="card">
                  <div className="card-head">
                    <span className="card-title">GROBID</span>
                    <span className="spacer" />
                    <span
                      className={`dot ${
                        !grobid ? "" : grobid.available ? "ok" : grobid.starting ? "warn" : "err"
                      }`}
                      title={grobid?.detail || undefined}
                    />
                    <span className="hint-inline">
                      {!grobid
                        ? t("检测中…")
                        : grobid.available
                          ? t("已连接")
                          : grobid.starting
                            ? t("正在启动")
                            : t("未连接")}
                    </span>
                    <button
                      className="icon-btn mini"
                      title={dirty ? t("先保存设置再检测") : t("检测")}
                      disabled={grobidBusy || dirty}
                      onClick={() => void loadGrobid()}
                    >
                      <RefreshCw size={12} />
                    </button>
                    <button
                      className="icon-btn mini"
                      title={t("查看 GROBID 配置教程")}
                      onClick={() => onOpenHelp("grobid-setup")}
                    >
                      <CircleHelp size={12} />
                    </button>
                  </div>

                  <label className="field">
                    <span className="field-label">{t("服务地址")}</span>
                    <input
                      className="input mono"
                      value={String(value("grobid_base"))}
                      placeholder="http://127.0.0.1:8070"
                      spellCheck={false}
                      onChange={(event) => set("grobid_base", event.target.value)}
                    />
                    <span className="field-hint">
                      {t("只接受本机回环地址；PDF 正文不会发到外部主机")}
                    </span>
                  </label>

                  <label className="field">
                    <span className="field-label">{t("启动脚本 / 程序路径")}</span>
                    <input
                      className="input mono"
                      value={String(value("grobid_launch_cmd"))}
                      placeholder="<PortableRoot>\\tools\\grobid\\start-grobid.bat"
                      spellCheck={false}
                      onChange={(event) => set("grobid_launch_cmd", event.target.value)}
                    />
                    <span className="field-hint">
                      {t("留空表示只检测不启动；支持 .bat / .cmd / .ps1 / .exe")}
                    </span>
                  </label>

                  <div className="field">
                    <span className="field-label">{t("开启 GROBID 时自动启动")}</span>
                    <div className="field-row">
                      <button
                        className={`switch${value("grobid_auto_start") === true ? " is-on" : ""}`}
                        role="switch"
                        aria-checked={value("grobid_auto_start") === true}
                        title={t("发现 GROBID 没开且配置了启动脚本时，自动在后台拉起")}
                        onClick={() =>
                          set("grobid_auto_start", value("grobid_auto_start") !== true)
                        }
                      >
                        <span className="knob" />
                      </button>
                      <span className="hint-inline">
                        {value("grobid_auto_start") === true ? t("已开启") : t("已关闭")}
                      </span>
                      <span className="spacer" />
                      <button
                        className="btn tiny"
                        disabled={
                          grobidBusy
                          || dirty
                          || !String(value("grobid_launch_cmd") || "").trim()
                        }
                        title={
                          dirty
                            ? t("先保存设置再启动")
                            : String(value("grobid_launch_cmd") || "").trim()
                              ? t("在后台静默启动，不会弹黑窗")
                              : t("先填写启动脚本路径")
                        }
                        onClick={() => void startGrobid()}
                      >
                        <Play size={11} /> {t("启动")}
                      </button>
                    </div>
                    {grobidNote ? <span className="field-hint">{grobidNote}</span> : null}
                  </div>
                </div>
              </div>

              {/* V3.1 Wave 8：Agent 引擎是"多行表单"，塞进 2×2 网格会让同一行
                  差出几百像素的空白。它自己占满一整行。 */}
              <AgentsCard onNotice={onNotice} onOpenHelp={onOpenHelp} />

              {/* V4.3-W40B：下载加速与外部下载器。它和 Agent 卡一样是"多行表单"，
                  所以同样占满一整行，而不是塞进上面的 5 卡片网格。 */}
              <DownloadersCard onNotice={onNotice} onOpenHelp={onOpenHelp} />

              {/* V3.4 Wave 21：MCP 卡片在网格之外，紧贴 Agent 卡下方，
                  从而保持 Wave 8 的 5 卡片网格契约不被破坏。 */}
              <McpCard onNotice={onNotice} onOpenHelp={onOpenHelp} />
            </div>
          ) : null}

          {section === "sources" ? (
            <SettingsSources onNotice={onNotice} onBusy={onBusy} onOpenHelp={onOpenHelp} />
          ) : null}

          {section === "help" ? (
            <Suspense fallback={null}>
              <LazyHelpPage
                targetAnchor={targetAnchor ?? ""}
                health={health}
                onOpenHelp={onOpenHelp}
              />
            </Suspense>
          ) : null}
        </div>
      </div>
    </div>
  );
}
