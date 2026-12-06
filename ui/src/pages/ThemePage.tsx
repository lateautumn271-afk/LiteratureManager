import { useState } from "react";
import { ChevronRight, FileCode2, FolderOpen, Monitor, Moon, RefreshCw, RotateCcw, Sun } from "lucide-react";
import type { ThemeSummary, ThemesPayload, UiSettings } from "../types";
import { resolveTokens } from "../theme";
import { useT } from "../i18n";

interface Props {
  payload: ThemesPayload | null;
  systemDark: boolean;
  busy: boolean;
  status?: string;
  prefs: Pick<UiSettings, "ui_contrast" | "ui_font_family" | "ui_font_size" | "ui_theme_overrides">;
  onPrefs: (patch: Partial<UiSettings>) => void;
  onSelect: (id: string) => void;
  onReload: () => void;
  onTemplate: () => void;
  onOpenDir: () => void;
}

const CORE_IDS = ["win11-system", "win11-light", "win11-dark"];
const MODES = [
  { id: "win11-system", label: "跟随系统", icon: Monitor },
  { id: "win11-light", label: "浅色", icon: Sun },
  { id: "win11-dark", label: "深色", icon: Moon },
];
const FONTS: Array<[UiSettings["ui_font_family"], string]> = [
  ["system", "系统默认"], ["segoe", "Segoe UI"], ["yahei", "微软雅黑"],
  ["inter", "Inter"], ["mono", "等宽字体"],
];
const COLORS: Array<["--lm-bg" | "--lm-fg" | "--lm-accent", string]> = [
  ["--lm-bg", "背景色"], ["--lm-fg", "前景色"], ["--lm-accent", "强调色"],
];

export default function ThemePage(props: Props) {
  const t = useT();
  const { payload, systemDark, busy, status, prefs, onPrefs, onSelect, onReload, onTemplate, onOpenDir } = props;
  const [advanced, setAdvanced] = useState(false);
  const [typing, setTyping] = useState<Record<string, string>>({});
  const active = payload?.active ?? "win11-system";
  const theme = payload?.theme ?? null;
  const dark = theme ? (theme.base === "dark" || systemDark) : systemDark;
  const mode = CORE_IDS.includes(active) ? active : (dark ? "win11-dark" : "win11-light");
  const tokens = theme ? resolveTokens(theme, systemDark) : {};
  const overrides = prefs.ui_theme_overrides ?? {};
  const themes: ThemeSummary[] = payload?.themes ?? [];
  const builtin = themes.filter((item) => CORE_IDS.includes(item.id) || CORE_PRESETS.includes(item.id));
  const plugins = themes.filter((item) => !builtin.includes(item));

  const setColour = (key: string, value: string) => {
    if (!/^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$/.test(value)) return;
    onPrefs({ ui_theme_overrides: { ...overrides, [key]: value.toLowerCase() } });
  };

  return (
    <div className="page appearance-page">
      <section className="card settings-rows">
        <div className="card-head"><span className="card-title">{t("外观")}</span></div>
        <div className="setting-row">
          <span className="setting-label">{t("主题风格")}</span>
          <div className="seg">
            {MODES.map(({ id, label, icon: Icon }) => (
              <button key={id} className={`seg-item${mode === id ? " is-active" : ""}`}
                onClick={() => onSelect(id)} title={t(label)}>
                <Icon size={13} /> {t(label)}
              </button>
            ))}
          </div>
        </div>
        <div className="setting-row">
          <span className="setting-label">{t("对比度")}</span>
          <div className="seg">
            {(["default", "high"] as const).map((option) => (
              <button key={option} className={`seg-item${prefs.ui_contrast === option ? " is-active" : ""}`}
                onClick={() => onPrefs({ ui_contrast: option })}>
                {t(option === "default" ? "默认" : "高对比度")}
              </button>
            ))}
          </div>
        </div>
        <div className="setting-row">
          <span className="setting-label">{t("字体")}</span>
          <select className="input" value={prefs.ui_font_family}
            onChange={(event) => onPrefs({ ui_font_family: event.target.value as UiSettings["ui_font_family"] })}>
            {FONTS.map(([value, label]) => <option key={value} value={value}>{t(label)}</option>)}
          </select>
        </div>
        <div className="setting-row">
          <span className="setting-label">{t("字体大小")}</span>
          <select className="input" value={prefs.ui_font_size}
            onChange={(event) => onPrefs({ ui_font_size: Number(event.target.value) })}>
            {[12, 13, 14, 15, 16].map((size) => <option key={size} value={size}>{size}px</option>)}
          </select>
        </div>
      </section>

      <section className="card settings-rows">
        <div className="card-head">
          <span className="card-title">{t(dark ? "深色主题" : "浅色主题")}</span>
          <span className="spacer" />
          <button className="icon-btn mini" title={t("重置自定义配色")}
            disabled={!Object.keys(overrides).length}
            onClick={() => onPrefs({ ui_theme_overrides: {} })}>
            <RotateCcw size={13} />
          </button>
          <select className="input" value={active} disabled={busy}
            onChange={(event) => onSelect(event.target.value)}>
            <optgroup label={t("内置主题")}>
              {builtin.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
            </optgroup>
            {plugins.length ? (
              <optgroup label={t("自定义主题插件")}>
                {plugins.map((item) => (
                  <option key={item.id} value={item.id} disabled={Boolean(item.error)}>
                    {item.name}{item.error ? ` · ${item.error}` : ""}
                  </option>
                ))}
              </optgroup>
            ) : null}
          </select>
        </div>
        {COLORS.map(([key, label]) => {
          const value = overrides[key] ?? tokens[key] ?? "#000000";
          return (
            <div className="setting-row" key={key}>
              <span className="setting-label">{t(label)}</span>
              <div className="colour-row">
                <input type="color" className="colour-swatch" value={value}
                  onChange={(event) => setColour(key, event.target.value)} />
                <input className="input mono colour-hex" value={typing[key] ?? value}
                  onChange={(event) => {
                    setTyping((prev) => ({ ...prev, [key]: event.target.value }));
                    setColour(key, event.target.value);
                  }}
                  onBlur={() => setTyping((prev) => { const next = { ...prev }; delete next[key]; return next; })} />
              </div>
            </div>
          );
        })}
        <div className="appearance-preview">
          <div className="preview-card">
            <strong>{t("效果预览")}</strong>
            <p className="preview-muted">{t("Zhang, 2024 · 生态学通报")}</p>
            <span className="badge accent">{t("已入库")}</span>
          </div>
          <pre className="preview-code">{`@article{zhang2024,\n  title = {Preview},\n  year  = {2024}\n}`}</pre>
        </div>
      </section>

      <section className="card settings-rows">
        <button className={`card-head advanced-head${advanced ? " is-open" : ""}`} onClick={() => setAdvanced((v) => !v)}>
          <ChevronRight size={14} className="advanced-caret" />
          <span className="card-title">{t("高级设置")}</span>
        </button>
        {advanced ? (
          <>
            <div className="setting-row">
              <span className="setting-label">{t("主题插件")}</span>
              <div className="toolbar">
                <button className="btn" onClick={onTemplate}><FileCode2 size={13} /> {t("生成模板")}</button>
                <button className="btn" onClick={onOpenDir}><FolderOpen size={13} /> {t("打开目录")}</button>
                <button className="btn" disabled={busy} onClick={onReload}><RefreshCw size={13} /> {t("热重载")}</button>
              </div>
            </div>
            {status ? <p className="hint-inline">{status}</p> : null}
            <div className="token-grid">
              {Object.entries(tokens).filter(([name]) => name.startsWith("--lm-")).map(([name, value]) => (
                <div className="token-cell" key={name}>
                  <span className="token-chip" style={{ background: value }} />
                  <span className="mono ellip" title={`${name}: ${value}`}>{name}</span>
                </div>
              ))}
            </div>
          </>
        ) : null}
      </section>
    </div>
  );
}

const CORE_PRESETS = ["dracula", "nord", "tokyo-night", "catppuccin-mocha", "one-dark", "github-light", "solarized-light"];
