import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Compass,
  Download,
  Library,
  PanelLeftClose,
  PanelLeftOpen,
  Palette,
  Settings as SettingsIcon,
  ShieldCheck,
  SquareTerminal,
} from "lucide-react";
import { api } from "./api";
import TerminalDock from "./components/TerminalDock";
import PlaceholderPage from "./pages/PlaceholderPage";
import SettingsPage from "./pages/SettingsPage";
import ThemePage from "./pages/ThemePage";
import { applyTheme, SYSTEM_QUERY, systemPrefersDark } from "./theme";
import type {
  Health,
  NavId,
  Overview,
  ThemesPayload,
  UiSettings,
} from "./types";

const NAV = [
  { id: "discover" as NavId, label: "发现与导入", icon: Compass },
  { id: "download" as NavId, label: "下载与补齐", icon: Download },
  { id: "library" as NavId, label: "文献库", icon: Library },
  { id: "review" as NavId, label: "待核实与报告", icon: ShieldCheck },
  { id: "theme" as NavId, label: "外观与主题", icon: Palette },
  { id: "settings" as NavId, label: "设置与帮助", icon: SettingsIcon },
];

const TITLES: Record<NavId, string> = {
  discover: "发现与导入",
  download: "下载与补齐",
  library: "文献库",
  review: "待核实与报告",
  theme: "外观与主题",
  settings: "设置与帮助",
};

function initialNav(): NavId {
  const raw =
    new URLSearchParams(location.search).get("page") ?? location.hash.replace("#", "");
  return NAV.some((item) => item.id === raw) ? (raw as NavId) : "discover";
}

export default function App() {
  const [nav, setNav] = useState<NavId>(initialNav);
  const [collapsed, setCollapsed] = useState(false);
  const [themes, setThemes] = useState<ThemesPayload | null>(null);
  const [settings, setSettings] = useState<UiSettings | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [systemDark, setSystemDark] = useState(systemPrefersDark);
  const [termOpen, setTermOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [fatal, setFatal] = useState("");

  const loadThemes = useCallback(async () => {
    const payload = await api.get<ThemesPayload>("/api/themes");
    setThemes(payload);
  }, []);

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const [themePayload, settingsPayload, healthPayload, overviewPayload] =
          await Promise.all([
            api.get<ThemesPayload>("/api/themes"),
            api.get<{ ok: boolean; settings: UiSettings }>("/api/settings/ui"),
            api.get<Health>("/api/health"),
            api.get<Overview>("/api/overview"),
          ]);
        if (!alive) return;
        setThemes(themePayload);
        setSettings(settingsPayload.settings);
        setHealth(healthPayload);
        setOverview(overviewPayload);
      } catch (error) {
        if (!alive) return;
        setFatal(error instanceof Error ? error.message : "无法连接本地服务");
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    const query = window.matchMedia(SYSTEM_QUERY);
    const handler = (event: MediaQueryListEvent) => setSystemDark(event.matches);
    query.addEventListener("change", handler);
    return () => query.removeEventListener("change", handler);
  }, []);

  useEffect(() => {
    if (!themes?.theme) return;
    applyTheme(themes.theme, systemDark);
  }, [themes, systemDark]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey && event.key === "`") {
        event.preventDefault();
        setTermOpen((current) => !current);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const dock = settings?.ui_terminal_dock ?? "bottom";

  const selectTheme = useCallback(async (id: string) => {
    setBusy(true);
    try {
      await api.post("/api/themes/select", { id });
      await loadThemes();
      setStatus(`已切换 · ${id}`);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "切换失败");
    } finally {
      setBusy(false);
    }
  }, [loadThemes]);

  const reloadThemes = useCallback(async () => {
    setBusy(true);
    try {
      const payload = await api.post<{ ok: boolean; themes: unknown[] }>(
        "/api/themes/reload",
      );
      await loadThemes();
      setStatus(`已重载 · ${payload.themes.length} 套`);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "重载失败");
    } finally {
      setBusy(false);
    }
  }, [loadThemes]);

  const exportTemplate = useCallback(async () => {
    setBusy(true);
    try {
      const payload = await api.post<{ ok: boolean; path: string }>(
        "/api/themes/template",
        {},
      );
      await loadThemes();
      setStatus(`模板已生成 · ${payload.path}`);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "生成失败");
    } finally {
      setBusy(false);
    }
  }, [loadThemes]);

  const openThemeDir = useCallback(async () => {
    try {
      await api.post("/api/themes/open-dir", {});
      setStatus("已打开主题目录");
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "打开失败");
    }
  }, []);

  const saveSettings = useCallback(async (patch: Partial<UiSettings>) => {
    setBusy(true);
    try {
      const payload = await api.patch<{ ok: boolean; settings: UiSettings }>(
        "/api/settings/ui",
        patch,
      );
      setSettings(payload.settings);
      await loadThemes();
      setStatus("已保存");
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "保存失败");
    } finally {
      setBusy(false);
    }
  }, [loadThemes]);

  const page = useMemo(() => {
    switch (nav) {
      case "theme":
        return (
          <ThemePage
            payload={themes}
            systemDark={systemDark}
            busy={busy}
            status={status}
            onSelect={(id) => void selectTheme(id)}
            onReload={() => void reloadThemes()}
            onTemplate={() => void exportTemplate()}
            onOpenDir={() => void openThemeDir()}
          />
        );
      case "settings":
        return (
          <SettingsPage
            settings={settings}
            health={health}
            busy={busy}
            status={status}
            onSave={(patch) => void saveSettings(patch)}
          />
        );
      case "library":
        return (
          <PlaceholderPage
            title="文献库"
            stage="M3"
            badge={
              <>
                <span className="badge accent">{overview?.libraries ?? 0} 库</span>
                <span className="badge">{overview?.works ?? 0} 文献</span>
                <span className="badge">{overview?.files ?? 0} 文件</span>
              </>
            }
            rows={5}
            note={
              overview?.latest_job
                ? `最近任务 #${overview.latest_job.id} · ${overview.latest_job.state}`
                : "暂无任务"
            }
          />
        );
      case "review":
        return (
          <PlaceholderPage
            title="待核实与报告"
            stage="M3"
            badge={<span className="badge">{overview?.job_items ?? 0} 条目</span>}
            rows={4}
            note="报告导出与逐条核实将在 M3 接入。"
          />
        );
      case "download":
        return (
          <PlaceholderPage
            title="下载与补齐"
            stage="M2"
            rows={4}
            note="来源选择、断点续传与校验归档将在 M2 接入。"
          />
        );
      default:
        return (
          <PlaceholderPage
            title="发现与导入"
            stage="M2"
            rows={4}
            note="DOI 解析、目录扫描与导入队列将在 M2 接入。"
          />
        );
    }
  }, [
    nav,
    themes,
    systemDark,
    busy,
    status,
    settings,
    health,
    overview,
    selectTheme,
    reloadThemes,
    exportTemplate,
    openThemeDir,
    saveSettings,
  ]);

  if (fatal) {
    return (
      <div className="page" style={{ padding: 32 }}>
        <h2 className="page-title">无法连接本地服务</h2>
        <p className="empty-note">{fatal}</p>
      </div>
    );
  }

  return (
    <div className="app">
      <aside className={`nav${collapsed ? " is-collapsed" : ""}`}>
        <div className="nav-head">
          <div className="nav-mark">LM</div>
          <span className="nav-wordmark">LiteratureManager</span>
          <button
            className="nav-toggle"
            title={collapsed ? "展开导航" : "收起导航"}
            onClick={() => setCollapsed((current) => !current)}
          >
            {collapsed ? <PanelLeftOpen size={15} /> : <PanelLeftClose size={15} />}
          </button>
        </div>
        <div className="nav-items">
          {NAV.map((item) => {
            const Icon = item.icon;
            return (
              <button
                key={item.id}
                className={`nav-item${nav === item.id ? " is-active" : ""}`}
                onClick={() => setNav(item.id)}
                title={item.label}
              >
                <Icon size={16} />
                <span className="nav-label">{item.label}</span>
              </button>
            );
          })}
        </div>
        <div className="nav-foot">
          <span className={`dot ${health?.db_locked ? "warn" : "ok"}`} />
          <span className="nav-foot-text">{health?.version ?? "—"}</span>
        </div>
      </aside>

      <div className="shell">
        <header className="topbar">
          <span className="topbar-title">{TITLES[nav]}</span>
          <span className="badge">{themes?.active ?? "—"}</span>
          <span className="topbar-spacer" />
          <div className="topbar-actions">
            {status ? <span className="hint-inline">{status}</span> : null}
            <button
              className={`icon-btn${termOpen ? " is-on" : ""}`}
              title="终端 (Ctrl+`)"
              onClick={() => setTermOpen((current) => !current)}
            >
              <SquareTerminal size={16} />
            </button>
          </div>
        </header>

        <div className="body">
          <div className="content">{page}</div>
        </div>

        <TerminalDock
          open={termOpen}
          dock={dock}
          onDockChange={(next) => void saveSettings({ ui_terminal_dock: next })}
          onClose={() => setTermOpen(false)}
          themeKey={themes?.active ?? "win11-system"}
          onNotice={setStatus}
        />
      </div>
    </div>
  );
}
