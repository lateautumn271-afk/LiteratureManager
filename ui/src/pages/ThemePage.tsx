import { useEffect, useState } from "react";
import {
  ChevronRight,
  FileCode2,
  FolderOpen,
  Monitor,
  Moon,
  RefreshCw,
  RotateCcw,
  Sun,
  Volume2,
  Zap,
} from "lucide-react";
import type { ThemeSummary, ThemesPayload, UiSettings } from "../types";
import { resolveTokens } from "../theme";
import { useT } from "../i18n";
import { configureSound, playSound } from "../sound";

/** 外观面板负责的四个偏好 + V4.0-W26 的动效/音效三件套。 */
type Prefs = Pick<
  UiSettings,
  | "ui_contrast"
  | "ui_font_family"
  | "ui_font_size"
  | "ui_theme_overrides"
  | "ui_sound_enabled"
  | "ui_sound_volume"
  | "ui_motion"
>;

interface Props {
  payload: ThemesPayload | null;
  systemDark: boolean;
  busy: boolean;
  status?: string;
  prefs: Prefs;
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
  /* V4.0.1（Wave 28）：只有 `system_auto` 的主题才跟系统走。
   *
   * 旧写法 `theme.base === "dark" || systemDark` 在深色 Windows 上把「Win11 浅色」
   * 也判成深色，于是卡片标题写着「深色主题」、色板给的是深色令牌——用户显式选了
   * 浅色，界面却告诉他这是深色。 */
  const dark = theme
    ? theme.base === "dark" || (Boolean(theme.system_auto) && systemDark)
    : systemDark;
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

  /* V4.0.1（Wave 28）：换主题时把色板上的草稿清掉。
   *
   * 草稿只该活在"同一次主题会话"里：换到 Dracula 之后还留着上一个主题的
   * `#ffffff` 草稿，输入框显示的就是一个与当前主题毫无关系的值。 */
  useEffect(() => {
    setTyping({});
  }, [active]);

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
        <div className="card-head">
          <span className="card-title">{t("动效与微交互音效")}</span>
          <span className="spacer" />
          <span className="hint-inline">{t("纯本地合成 · 无音频文件")}</span>
        </div>

        {/* 音效开关：关掉后 sound.ts 一次都不合成，不只是静音。 */}
        <div className="setting-row">
          <span className="setting-label">{t("微交互音效")}</span>
          <div className="field-row">
            <button
              className={`switch${prefs.ui_sound_enabled !== false ? " is-on" : ""}`}
              role="switch"
              aria-checked={prefs.ui_sound_enabled !== false}
              title={t("点击、切换、展开、完成时给一记很轻的合成音")}
              onClick={() => {
                const next = prefs.ui_sound_enabled === false;
                onPrefs({ ui_sound_enabled: next });
                // 立刻同步，试听/后续点击不用等一次保存往返。
                configureSound({ enabled: next, volume: prefs.ui_sound_volume });
                if (next) playSound("toggle");
              }}
            >
              <span className="knob" />
            </button>
            <span className="hint-inline">
              {prefs.ui_sound_enabled !== false ? t("已开启") : t("已关闭")}
            </span>
          </div>
        </div>

        {/* 音量：0–100% 滑块 + 一记试听（tap → success）。 */}
        <div className="setting-row">
          <span className="setting-label">{t("音量")}</span>
          <div className="field-row sound-volume">
            <input
              type="range"
              className="range"
              min={0}
              max={100}
              step={5}
              value={Math.round((prefs.ui_sound_volume ?? 0.35) * 100)}
              disabled={prefs.ui_sound_enabled === false}
              aria-label={t("音量")}
              onChange={(event) => {
                const volume = Math.round(Number(event.target.value)) / 100;
                onPrefs({ ui_sound_volume: volume });
                configureSound({ enabled: prefs.ui_sound_enabled !== false, volume });
              }}
              onPointerUp={() => {
                if (prefs.ui_sound_enabled !== false) playSound("tap");
              }}
            />
            <span className="mono sound-volume-n">
              {Math.round((prefs.ui_sound_volume ?? 0.35) * 100)}%
            </span>
            <button
              className="btn tiny"
              disabled={prefs.ui_sound_enabled === false || (prefs.ui_sound_volume ?? 0) <= 0}
              title={t("按当前音量试听：轻叩 → 完成音")}
              onClick={() => {
                configureSound({
                  enabled: true,
                  volume: prefs.ui_sound_volume ?? 0.35,
                });
                playSound("tap");
                window.setTimeout(() => playSound("success"), 180);
              }}
            >
              <Volume2 size={12} /> {t("试听")}
            </button>
          </div>
        </div>

        {/* 动效模式：与系统 prefers-reduced-motion 走同一条 CSS 分支。 */}
        <div className="setting-row">
          <span className="setting-label">{t("动效模式")}</span>
          <div className="seg">
            {(["full", "reduced"] as const).map((option) => (
              <button
                key={option}
                className={`seg-item${(prefs.ui_motion ?? "full") === option ? " is-active" : ""}`}
                onClick={() => onPrefs({ ui_motion: option })}
                title={option === "full"
                  ? t("滑动、弹入、按压反馈全开")
                  : t("只保留淡入，去掉位移与缩放")}
              >
                <Zap size={12} /> {t(option === "full" ? "完整" : "减弱")}
              </button>
            ))}
          </div>
        </div>
        <span className="field-hint">
          {t("音效只在点击、切换、展开与完成时响；悬停与键盘输入永远静音")}
        </span>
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
