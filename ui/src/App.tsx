import { useCallback, useEffect, useRef, useState } from "react";
import {
  Bell,
  Compass,
  Download,
  Library,
  Settings as SettingsIcon,
  ShieldCheck,
  SquareTerminal,
} from "lucide-react";
import { api } from "./api";
import TerminalDock, { type TerminalHandle } from "./components/TerminalDock";
import AcquirePage from "./pages/AcquirePage";
import DiscoverPage from "./pages/DiscoverPage";
import LibraryPage from "./pages/LibraryPage";
import ReviewReportsPage from "./pages/ReviewReportsPage";
import SettingsShell from "./pages/SettingsShell";
import { applyTheme, SYSTEM_QUERY, systemPrefersDark } from "./theme";
import type {
  BibRecordDict,
  Health,
  NavId,
  Overview,
  SettingsSection,
  Stage3Attention,
  ThemesPayload,
  UiSettings,
} from "./types";

const NAV = [
  { id: "discover" as NavId, label: "发现与导入", icon: Compass },
  { id: "download" as NavId, label: "下载与补齐", icon: Download },
  { id: "library" as NavId, label: "文献库", icon: Library },
  { id: "review" as NavId, label: "待核实与报告", icon: ShieldCheck },
];

const TITLES: Record<NavId, string> = {
  discover: "发现与导入",
  download: "下载与补齐",
  library: "文献库",
  review: "待核实与报告",
};

function initialNav(): NavId {
  const raw =
    new URLSearchParams(location.search).get("page") ?? location.hash.replace("#", "");
  return NAV.some((item) => item.id === raw) ? (raw as NavId) : "discover";
}

export default function App() {
  const [nav, setNav] = useState<NavId>(initialNav);
  const [attention, setAttention] = useState<Stage3Attention | null>(null);
  const [collapsed, setCollapsed] = useState(false);
  const [themes, setThemes] = useState<ThemesPayload | null>(null);
  const [settings, setSettings] = useState<UiSettings | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [overview, setOverview] = useState<Overview | null>(null);
  const [systemDark, setSystemDark] = useState(systemPrefersDark);
  const [termOpen, setTermOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [section, setSection] = useState<SettingsSection>("appearance");
  const [queue, setQueue] = useState<BibRecordDict[]>([]);
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [fatal, setFatal] = useState("");
  const terminalRef = useRef<TerminalHandle>(null);

  const loadThemes = useCallback(async () => {
    setThemes(await api.get<ThemesPayload>("/api/themes"));
  }, []);

  const loadOverview = useCallback(async () => {
    try {
      setOverview(await api.get<Overview>("/api/overview"));
    } catch {
      /* a Stage-2 run owns the DB; the acquire page streams progress instead */
    }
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

  const sendPromptToTerminal = useCallback(async (prompt: string) => {
    setTermOpen(true);
    const sessionId = await terminalRef.current?.openAndRunCodeBuddy(prompt);
    if (!sessionId) throw new Error("终端不可用");
  }, []);

  const refreshOverview = useCallback(() => {
    void loadOverview();
  }, [loadOverview]);

  const openSettings = useCallback((next: SettingsSection) => {
    setSection(next);
    setSettingsOpen(true);
  }, []);

  // Live pages stay mounted: switching tabs must not drop a parsed list, a
  // selected work, or tear down the /ws/pipeline subscription.
  useEffect(() => {
    let cancelled = false;
    const load = async () => {
      try {
        const payload = await api.get<{ ok: boolean; attention: Stage3Attention }>(
          "/api/stage3/attention",
        );
        if (!cancelled) setAttention(payload.attention);
      } catch {
        /* the badge is cosmetic: never surface a poll failure */
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), 15000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [nav]);

  const panes = (
    <>
      <div className="pane" hidden={nav !== "discover"}>
        <DiscoverPage
          onQueue={(records) => {
            setQueue(records);
            setNav("download");
            setStatus(`已入队 ${records.length} 条`);
          }}
        />
      </div>
      <div className="pane" hidden={nav !== "download"}>
        <AcquirePage
          queue={queue}
          onConsumed={() => setQueue([])}
          onRemoveQueued={(index) =>
            setQueue((current) => current.filter((_, position) => position !== index))
          }
          onClearQueue={() => setQueue([])}
          onSendPrompt={sendPromptToTerminal}
          onNotice={setStatus}
          onOverviewRefresh={refreshOverview}
        />
      </div>
      <div className="pane" hidden={nav !== "library"}>
        <LibraryPage onChanged={refreshOverview} onNotice={setStatus} />
      </div>
      <div className="pane" hidden={nav !== "review"}>
        <ReviewReportsPage onNotice={setStatus} onOpenSettings={openSettings} />
      </div>
    </>
  );

  if (fatal) {
    return (
      <div className="page" style={{ padding: 32 }}>
        <h2 className="page-title">无法连接本地服务</h2>
        <p className="empty-note">{fatal}</p>
      </div>
    );
  }

  return (
    <>
      <div className="app">
        <aside className={`nav${collapsed ? " is-collapsed" : ""}`}>
          <div className="nav-head">
            <button
              type="button"
              className="nav-mark"
              title={collapsed ? "展开导航" : "收起导航"}
              onClick={() => setCollapsed((current) => !current)}
            >
              LM
            </button>
            <span className="nav-wordmark">LiteratureManager</span>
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
          <div className="nav-settings">
            <button
              className="nav-item"
              onClick={() => openSettings("appearance")}
              title="设置"
            >
              <SettingsIcon size={16} />
              <span className="nav-label">设置</span>
            </button>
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
            <span className="badge">{overview?.works ?? 0} 文献</span>
            <span className="badge">{overview?.files ?? 0} 文件</span>
            <span className="topbar-spacer" />
            {attention?.active && nav !== "download" ? (
              <button
                className="attention-badge"
                title={`${attention.publisher} 有 ${attention.count} 篇需要人工处理，点击前往`}
                onClick={() => setNav("download")}
              >
                <Bell size={12} />
                {attention.count ? `${attention.count} 篇待处理` : "需要人工处理"}
              </button>
            ) : null}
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
            <div className="content">
              {panes}
            </div>
          </div>

          <TerminalDock
            ref={terminalRef}
            open={termOpen}
            dock={dock}
            onDockChange={(next) => void saveSettings({ ui_terminal_dock: next })}
            onClose={() => setTermOpen(false)}
            onRequestOpen={() => setTermOpen(true)}
            themeKey={themes?.active ?? "win11-system"}
            onNotice={setStatus}
            onAttention={(next) => setAttention(next as Stage3Attention)}
          />
        </div>
      </div>

      {settingsOpen ? (
        <SettingsShell
          section={section}
          onSection={setSection}
          onClose={() => setSettingsOpen(false)}
          themes={themes}
          systemDark={systemDark}
          settings={settings}
          health={health}
          busy={busy}
          status={status}
          onSelectTheme={(id) => void selectTheme(id)}
          onReloadThemes={() => void reloadThemes()}
          onTemplate={() => void exportTemplate()}
          onOpenDir={() => void openThemeDir()}
          onSave={(patch) => void saveSettings(patch)}
          onNotice={setStatus}
          onBusy={setBusy}
        />
      ) : null}
    </>
  );
}
