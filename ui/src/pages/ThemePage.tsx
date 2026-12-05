import { Check, FileCode2, FolderOpen, RefreshCw, Sun, Moon, Monitor } from "lucide-react";
import type { CSSProperties } from "react";
import type { ThemeSummary, ThemesPayload } from "../types";
import { resolveTokens } from "../theme";
import { useT } from "../i18n";

interface Props {
  payload: ThemesPayload | null;
  systemDark: boolean;
  busy: boolean;
  status?: string;
  onSelect: (id: string) => void;
  onReload: () => void;
  onTemplate: () => void;
  onOpenDir: () => void;
}

const MODES = [
  { id: "win11-system", label: "跟随系统", icon: Monitor },
  { id: "win11-light", label: "浅色", icon: Sun },
  { id: "win11-dark", label: "深色", icon: Moon },
];

export default function ThemePage(props: Props) {
  const t = useT();
  const { payload, systemDark, busy, status, onSelect, onReload, onTemplate, onOpenDir } = props;
  const active = payload?.active ?? "win11-system";
  const mode = MODES.some((item) => item.id === active) ? active : null;
  const tokens = payload?.theme ? resolveTokens(payload.theme, systemDark) : {};

  const palette = [
    "--lm-bg",
    "--lm-bg-card",
    "--lm-fg",
    "--lm-fg-muted",
    "--lm-accent",
    "--lm-border",
    "--lm-terminal-bg",
    "--lm-terminal-fg",
  ].filter((name) => Boolean(tokens[name]));

  return (
    <div className="page">
      <div className="page-head">
        <h2 className="page-title">{t("外观与主题")}</h2>
        <span className="badge accent">{payload?.themes.length ?? 0} {t("套")}</span>
      </div>

      <div className="card">
        <div className="card-head">
          <span className="card-title">{t("内置模式")}</span>
          <span className="spacer" />
          <div className="seg">
            {MODES.map((item) => {
              const Icon = item.icon;
              return (
                <button
                  key={item.id}
                  className={`seg-item${mode === item.id ? " is-active" : ""}`}
                  disabled={busy}
                  onClick={() => onSelect(item.id)}
                  title={t(item.label)}
                >
                  <Icon size={13} />
                  {t(item.label)}
                </button>
              );
            })}
          </div>
        </div>
        <div className="toolbar">
          <button className="btn" onClick={onTemplate} disabled={busy}>
            <FileCode2 size={13} /> {t("生成模板")}
          </button>
          <button className="btn" onClick={onOpenDir} disabled={busy}>
            <FolderOpen size={13} /> {t("打开目录")}
          </button>
          <button className="btn" onClick={onReload} disabled={busy}>
            <RefreshCw size={13} /> {t("热重载")}
          </button>
          <span className="spacer" />
          <span className="hint-inline">{status}</span>
        </div>
      </div>

      <div className="theme-grid">
        {(payload?.themes ?? []).map((theme) => (
          <ThemeCard
            key={theme.id}
            theme={theme}
            active={theme.id === active}
            onSelect={() => onSelect(theme.id)}
            systemDark={systemDark}
          />
        ))}
      </div>

      <div className="card">
        <div className="card-head">
          <span className="card-title">{t("Token 预览")}</span>
          <span className="spacer" />
          <span className="badge">{payload?.theme.base ?? "light"}</span>
          <span className="badge">{payload?.theme.backdrop ?? "mica"}</span>
        </div>
        <div className="palette">
          {palette.map((name) => (
            <div className="swatch" key={name}>
              <div className="swatch-chip" style={{ background: tokens[name] }} />
              <div className="swatch-name" title={tokens[name]}>{name}</div>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}

function ThemeCard({
  theme,
  active,
  onSelect,
  systemDark,
}: {
  theme: ThemeSummary;
  active: boolean;
  onSelect: () => void;
  systemDark: boolean;
}) {
  const dark = theme.base === "dark" || Boolean(theme.system_auto && systemDark);
  const vars = {
    "--preview-subtle": dark ? "#2a2a2a" : "#e6e6e6",
    "--preview-card": dark ? "#333333" : "#ffffff",
    "--preview-border": dark ? "rgba(255,255,255,0.12)" : "rgba(0,0,0,0.08)",
    "--preview-fg": dark ? "#f2f2f2" : "#1a1a1a",
    "--preview-accent": dark ? "#4cc2ff" : "#0067c0",
  } as CSSProperties;

  return (
    <button
      className={`theme-card${active ? " is-active" : ""}`}
      onClick={onSelect}
      disabled={Boolean(theme.error)}
      title={theme.error ? `${theme.error.code}` : theme.name}
    >
      <div className="theme-preview" style={vars}>
        <div className="bar" />
        <div className="panel">
          <div className="line" style={{ width: "64%" }} />
          <div className="line accent" />
          <div className="chip" />
        </div>
      </div>
      <div className="theme-meta">
        <span className="theme-name">{theme.name}</span>
        {active ? <Check size={13} /> : null}
        <span className="theme-tag">
          {theme.builtin ? (theme.system_auto ? "auto" : theme.base) : theme.base}
        </span>
      </div>
      {theme.error ? <div className="theme-error">{theme.error.code}</div> : null}
    </button>
  );
}
