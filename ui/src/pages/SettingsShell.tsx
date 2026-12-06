import { useEffect, useMemo, useState } from "react";
import {
  ArrowLeft,
  Bell,
  CircleHelp,
  KeyRound,
  Palette,
  Save,
  SlidersHorizontal,
  Wand2,
} from "lucide-react";
import { api } from "../api";
import AgentsCard from "../components/AgentsCard";
import { useI18n } from "../i18n";
import HelpPage from "./HelpPage";
import SettingsSources from "./SettingsSources";
import ThemePage from "./ThemePage";
import type {
  DiagnosticsPayload,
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

  useEffect(() => {
    void loadDiagnostics();
  }, []);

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
  const dirty = Object.keys(draft).length > 0;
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

                {/* V3.1 Wave 7：引擎注册表独立成卡——它管的是"能不能打开"，
                    上面那张卡管的是"CodeBuddy 装在哪"，混在一起会让人以为
                    只有 CodeBuddy 一种引擎。 */}
                <AgentsCard onNotice={onNotice} onOpenHelp={onOpenHelp} />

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
              </div>
            </div>
          ) : null}

          {section === "sources" ? (
            <SettingsSources onNotice={onNotice} onBusy={onBusy} onOpenHelp={onOpenHelp} />
          ) : null}

          {section === "help" ? (
            <HelpPage
              targetAnchor={targetAnchor ?? ""}
              health={health}
              onOpenHelp={onOpenHelp}
            />
          ) : null}
        </div>
      </div>
    </div>
  );
}
