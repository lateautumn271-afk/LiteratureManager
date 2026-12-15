import { forwardRef, useCallback, useEffect, useImperativeHandle, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
// 随组件一起懒加载：主首屏不再为"可能永不打开"的终端付 290 kB 的代价。
import "@xterm/xterm/css/xterm.css";
import { Check, ChevronDown, Plus, SquareTerminal, X } from "lucide-react";
import { api, wsUrl } from "../api";
import { loadUiState, peekUiState, saveTerminalSize } from "../lib/uiState";
import type { AgentsPayload, TerminalSession } from "../types";
import { useT } from "../i18n";

export interface TerminalHandle {
  /** Reveal the dock, reuse (or create) the *default* agent tab, and type a prompt. */
  openAgent: (prompt?: string) => Promise<string | null>;
}

interface DockProps {
  open: boolean;
  dock: "bottom" | "right";
  onDockChange: (dock: "bottom" | "right") => void;
  onClose: () => void;
  onRequestOpen: () => void;
  themeKey: string;
  onNotice: (text: string) => void;
  /** Stage-3 的 [LM_ATTENTION] 事件：WebSocket 直推，无需轮询。 */
  onAttention?: (attention: unknown) => void;
}

interface Tab {
  id: string;
  /** 任意已注册引擎的 id，或 `powershell`。 */
  preset: string;
  title: string;
  pid: number | null;
}

type Dock = "bottom" | "right";

interface Engine {
  id: string;
  name: string;
}

/** 伺服端不可达时的兜底：至少还能开一个 shell 和一个 CodeBuddy。 */
const FALLBACK_ENGINES: Engine[] = [
  { id: "codebuddy", name: "CodeBuddy" },
  { id: "powershell", name: "PowerShell" },
];

const PRESET_KEY = "lm.terminal.preset";

const SIZE_KEYS: Record<Dock, string> = {
  bottom: "lm.terminal.size.bottom",
  right: "lm.terminal.size.right",
};

const DEFAULT_SIZE: Record<Dock, number> = { bottom: 260, right: 440 };

/** `ui_terminal_sizes` 里的槽位名。 */
const SIZE_SLOTS: Record<Dock, string> = { bottom: "size.bottom", right: "size.right" };

function loadSize(dock: Dock): number {
  /* V4.3.1-W43B：服务端尺寸优先（跨重启、跨随机端口），localStorage 只作兜底。 */
  const remote = peekUiState()?.terminalSizes?.[SIZE_SLOTS[dock]];
  const fromRemote = Number(remote);
  if (Number.isFinite(fromRemote) && fromRemote > 100) return fromRemote;
  const stored = Number(localStorage.getItem(SIZE_KEYS[dock]));
  return Number.isFinite(stored) && stored > 100 ? stored : DEFAULT_SIZE[dock];
}

/** Each dock is bounded by the *window* axis it consumes, not by a shared cap. */
function clampSize(dock: Dock, value: number): number {
  if (dock === "right") {
    return Math.min(Math.max(value, 240), Math.max(300, window.innerWidth - 280));
  }
  return Math.min(Math.max(value, 140), Math.max(200, window.innerHeight - 180));
}

const TerminalDock = forwardRef<TerminalHandle, DockProps>(function TerminalDock(props, ref) {
  const t = useT();
  const { open, dock, onDockChange, onClose, onRequestOpen, themeKey, onNotice,
    onAttention } = props;
  const [tabs, setTabs] = useState<Tab[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [sizes, setSizes] = useState<Record<Dock, number>>(() => ({
    bottom: loadSize("bottom"),
    right: loadSize("right"),
  }));
  const [dragging, setDragging] = useState(false);
  const [engines, setEngines] = useState<Engine[]>(FALLBACK_ENGINES);
  const [defaultAgent, setDefaultAgent] = useState("codebuddy");
  const [preset, setPreset] = useState<string>(() => {
    const stored = localStorage.getItem(PRESET_KEY);
    return stored || "codebuddy";
  });
  const [menuAnchor, setMenuAnchor] = useState<
    { left: number; top: number; bottom: number } | null
  >(null);
  const tabsRef = useRef<Tab[]>([]);

  const size = sizes[dock];
  const engineName = useCallback(
    (id: string): string =>
      engines.find((engine) => engine.id === id)?.name ?? id,
    [engines],
  );

  useEffect(() => {
    tabsRef.current = tabs;
  }, [tabs]);

  useEffect(() => {
    localStorage.setItem(PRESET_KEY, preset);
  }, [preset]);

  // The engine list is the single source of truth for what the "+" menu offers.
  // Reading it here (instead of hardcoding two presets) is what makes a
  // user-added Codex/Claude tab possible without touching this component.
  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const payload = await api.get<AgentsPayload>("/api/agents");
        if (!alive) return;
        const listed: Engine[] = (payload.agents ?? [])
          .filter((agent) => agent.enabled)
          .map((agent) => ({ id: agent.id, name: agent.name }));
        const next: Engine[] = [{ id: "powershell", name: "PowerShell" }, ...listed];
        setEngines(next.length > 1 ? next : FALLBACK_ENGINES);
        const preferred = payload.default_agent_id || "codebuddy";
        setDefaultAgent(preferred);
        setPreset((current) =>
          next.some((engine) => engine.id === current) ? current : preferred,
        );
      } catch {
        /* offline: the fallback pair still works */
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  useEffect(() => {
    if (!menuAnchor) return;
    // Bubble phase, not capture: the menu and the caret stop propagation so a
    // click on them is not treated as a click outside.
    const close = () => setMenuAnchor(null);
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") close();
    };
    window.addEventListener("pointerdown", close);
    window.addEventListener("resize", close);
    window.addEventListener("blur", close);
    document.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("pointerdown", close);
      window.removeEventListener("resize", close);
      window.removeEventListener("blur", close);
      document.removeEventListener("keydown", onKey);
    };
  }, [menuAnchor]);

  // Both docks put the caret near a window edge on some window shape; flipping
  // up and clamping left keeps the list fully on screen either way.
  const menuStyle = useMemo(() => {
    if (!menuAnchor) return undefined;
    const width = 184;
    const height = engines.length * 28 + 12;
    const flipUp = menuAnchor.bottom + height + 8 > window.innerHeight;
    return {
      left: Math.max(8, Math.min(menuAnchor.left, window.innerWidth - width - 8)),
      top: flipUp
        ? Math.max(8, menuAnchor.top - height - 4)
        : menuAnchor.bottom + 4,
      width,
    } as React.CSSProperties;
  }, [menuAnchor, engines.length]);

  useEffect(() => {
    localStorage.setItem(SIZE_KEYS.bottom, String(Math.round(sizes.bottom)));
    localStorage.setItem(SIZE_KEYS.right, String(Math.round(sizes.right)));
    /* V4.3.1-W43B：同步写服务端（内部防抖 350ms，只合并自己这两个槽位）。 */
    saveTerminalSize(SIZE_SLOTS.bottom, Math.round(sizes.bottom));
    saveTerminalSize(SIZE_SLOTS.right, Math.round(sizes.right));
  }, [sizes]);

  /* 挂载时把服务端尺寸取回来；取回之前用 localStorage 的值，取回之后覆盖。 */
  useEffect(() => {
    let alive = true;
    void loadUiState().then(() => {
      if (!alive) return;
      setSizes({ bottom: loadSize("bottom"), right: loadSize("right") });
    });
    return () => {
      alive = false;
    };
  }, []);

  const createSession = useCallback(
    async (target: string): Promise<Tab | null> => {
      setBusy(true);
      try {
        const payload = await api.post<{ ok: boolean; session: TerminalSession }>(
          "/api/terminal/sessions",
          { preset: target, cols: 120, rows: 30 },
        );
        const session = payload.session;
        const tab: Tab = {
          id: session.id,
          preset: target,
          title: session.title,
          pid: session.pid,
        };
        setTabs((current) => [...current, tab]);
        setActiveId(session.id);
        return tab;
      } catch (error) {
        onNotice(error instanceof Error ? error.message : t("终端启动失败"));
        return null;
      } finally {
        setBusy(false);
      }
    },
    [onNotice, t],
  );

  const closeTab = useCallback(async (id: string) => {
    setTabs((current) => {
      const next = current.filter((tab) => tab.id !== id);
      setActiveId((active) => (active === id ? next[next.length - 1]?.id ?? null : active));
      return next;
    });
    try {
      await api.remove(`/api/terminal/sessions/${id}`);
    } catch {
      /* the PTY may already be gone */
    }
  }, []);

  useImperativeHandle(
    ref,
    () => ({
      openAgent: async (prompt?: string) => {
        onRequestOpen();
        // The tab bar is a local guess: the PTY may have exited while the window
        // was hidden. Ask the server which sessions are still alive, then drop
        // the dead tabs so the bar stops lying about them.
        let live: Set<string> | null = null;
        try {
          const payload = await api.get<{ ok: boolean; sessions: TerminalSession[] }>(
            "/api/terminal/sessions",
          );
          live = new Set(
            (payload.sessions ?? []).filter((item) => !item.closed).map((item) => item.id),
          );
          if (tabsRef.current.some((tab) => !live?.has(tab.id))) {
            setTabs((current) => current.filter((tab) => live?.has(tab.id)));
          }
        } catch {
          live = null;
        }

        // V3.1 Wave 7: "the agent" means the user's default engine, not a
        // hardcoded CodeBuddy tab. A Codex user must not be handed a CodeBuddy
        // window when the Stage-3 handoff fires.
        const usable = (tab: Tab) => (live ? live.has(tab.id) : true);
        let target = tabsRef.current.find(
          (tab) => tab.preset === defaultAgent && usable(tab),
        ) ?? null;
        const reused = Boolean(target);
        if (!target) target = await createSession(defaultAgent);
        if (!target) return null;
        setActiveId(target.id);
        if (prompt) {
          const text = prompt.replace(/\r\n/g, "\n").trim();
          try {
            await api.post(`/api/terminal/sessions/${target.id}/input`, {
              data: text,
              // A fresh tab needs the banner to appear first: Ink clears anything
              // typed before it owns the screen. A live tab is already painted.
              wait_ready: !reused,
              submit: true,
            });
          } catch (error) {
            // Surface the real reason (E_PTY_CLOSED and friends) to the caller:
            // a generic "终端不可用" hides exactly what the user needs to fix.
            onNotice(error instanceof Error ? error.message : t("终端写入失败"));
            throw error instanceof Error ? error : new Error(t("终端写入失败"));
          }
        }
        return target.id;
      },
    }),
    [createSession, defaultAgent, onNotice, onRequestOpen, t],
  );

  // Listeners are attached inside the pointerdown handler, not in an effect:
  // waiting for a re-render drops every move that lands in the first frame.
  const beginDrag = useCallback(
    (event: React.PointerEvent<HTMLDivElement>) => {
      event.preventDefault();
      const start = dock === "bottom" ? event.clientY : event.clientX;
      const base = sizes[dock];
      try {
        event.currentTarget.setPointerCapture(event.pointerId);
      } catch {
        /* very old engines: the window listeners still carry the drag */
      }
      document.body.style.userSelect = "none";
      setDragging(true);

      const onMove = (move: PointerEvent) => {
        const delta = dock === "bottom" ? start - move.clientY : start - move.clientX;
        setSizes((current) => ({ ...current, [dock]: clampSize(dock, base + delta) }));
      };
      const finish = () => {
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", finish);
        window.removeEventListener("pointercancel", finish);
        document.body.style.userSelect = "";
        setDragging(false);
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", finish);
      window.addEventListener("pointercancel", finish);
    },
    [dock, sizes],
  );

  useEffect(() => {
    const onResize = () =>
      setSizes((current) => ({ ...current, [dock]: clampSize(dock, current[dock]) }));
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, [dock]);

  const active = tabs.find((tab) => tab.id === activeId) ?? null;

  return (
    <div
      className={`terminal dock-${dock}${open ? "" : " is-hidden"}${dragging ? " is-dragging" : ""}`}
      style={dock === "bottom" ? { height: size } : { width: size }}
    >
      <div
        className="resizer"
        role="separator"
        aria-orientation={dock === "bottom" ? "horizontal" : "vertical"}
        onPointerDown={beginDrag}
      />
      <div className={`terminal-bar${tabs.length === 0 ? " is-empty" : ""}`}>
        <div className="tabs">
          {tabs.map((tab) => (
            <span
              key={tab.id}
              className={`tab${tab.id === activeId ? " is-active" : ""}`}
              onClick={() => setActiveId(tab.id)}
              role="tab"
              aria-selected={tab.id === activeId}
            >
              <SquareTerminal size={13} />
              {tab.title}
              <button
                className="tab-close"
                title={t("关闭标签")}
                onClick={(event) => {
                  event.stopPropagation();
                  void closeTab(tab.id);
                }}
              >
                <X size={12} />
              </button>
            </span>
          ))}
          <div className="term-new-split">
            <button
              className="term-new-main"
              disabled={busy}
              title={t("新建 {shell} 标签", { shell: engineName(preset) })}
              onClick={() => void createSession(preset)}
            >
              <Plus size={12} /> {engineName(preset)}
            </button>
            <button
              className={`term-new-caret${menuAnchor ? " is-open" : ""}`}
              disabled={busy}
              title={t("选择终端类型")}
              aria-haspopup="menu"
              aria-expanded={Boolean(menuAnchor)}
              onPointerDown={(event) => event.stopPropagation()}
              onClick={(event) => {
                const rect = event.currentTarget.getBoundingClientRect();
                setMenuAnchor((current) =>
                  current
                    ? null
                    : { left: rect.left, top: rect.top, bottom: rect.bottom },
                );
              }}
            >
              <ChevronDown size={12} />
            </button>
          </div>
        </div>
        <div className="terminal-actions">
          {active?.pid ? <span className="term-status">PID {active.pid}</span> : null}
          <button
            className="icon-btn term-icon"
            title={t(dock === "bottom" ? "停靠到右侧" : "停靠到底部")}
            onClick={() => onDockChange(dock === "bottom" ? "right" : "bottom")}
          >
            {dock === "bottom" ? <ArrowIcon to="right" /> : <ArrowIcon to="bottom" />}
          </button>
          <button
            className="icon-btn term-icon"
            title={t("隐藏终端 (Ctrl+`)")}
            onClick={onClose}
          >
            <X size={14} />
          </button>
        </div>
      </div>
      <div className="term-host">
        {tabs.length === 0 ? (
          <div className="term-empty">
            <div className="term-empty-inner">
              {/* V4.3.1-W45B：圆角徽章 + 安静标题 + kbd 胶囊 + 居中启动网格。
                  窄右坞下不再贴着左边框，宽幅底坞下也不会被拉成一条细线。 */}
              <div className="term-empty-badge">
                <SquareTerminal size={20} />
              </div>
              <div className="term-empty-title">{t("还没有打开的会话")}</div>
              <div className="term-empty-hint">
                <kbd>Ctrl</kbd>
                <span>+</span>
                <kbd>`</kbd>
                <span>{t("随时唤出")}</span>
              </div>
              <div className="term-launch-grid">
                {engines.map((engine) => (
                  <button
                    key={engine.id}
                    className={`btn${engine.id === preset ? " is-preset" : ""}`}
                    onClick={() => void createSession(engine.id)}
                    disabled={busy}
                  >
                    <Plus size={13} /> {engine.name}
                  </button>
                ))}
              </div>
            </div>
          </div>
        ) : null}
        {tabs.map((tab) => (
          <TerminalView
            key={tab.id}
            sessionId={tab.id}
            visible={open && tab.id === activeId}
            themeKey={themeKey}
            onAttention={onAttention}
          />
        ))}
      </div>
      {menuAnchor && menuStyle
        ? createPortal(
            <div
              className="term-menu"
              role="menu"
              style={menuStyle}
              onPointerDown={(event) => event.stopPropagation()}
              onContextMenu={(event) => event.preventDefault()}
            >
              {engines.map((engine) => (
                <button
                  key={engine.id}
                  role="menuitemradio"
                  aria-checked={engine.id === preset}
                  className="term-menu-item"
                  onClick={() => {
                    setPreset(engine.id);
                    setMenuAnchor(null);
                    void createSession(engine.id);
                  }}
                >
                  <span className="term-menu-check">
                    {engine.id === preset ? <Check size={12} /> : null}
                  </span>
                  {engine.name}
                </button>
              ))}
            </div>,
            document.body,
          )
        : null}
    </div>
  );
});

export default TerminalDock;

function ArrowIcon({ to }: { to: "right" | "bottom" }) {
  const path = to === "right" ? "M4 8h12M12 4l4 4-4 4" : "M8 4v12M4 12l4 4 4-4";
  return (
    <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden>
      <path d={path} stroke="currentColor" strokeWidth="1.4" strokeLinecap="round"
        strokeLinejoin="round" />
    </svg>
  );
}

interface ViewProps {
  sessionId: string;
  visible: boolean;
  themeKey: string;
  onAttention?: (attention: unknown) => void;
}

function terminalTheme(): Record<string, string> {
  const computed = getComputedStyle(document.documentElement);
  const read = (name: string, fallback: string) =>
    computed.getPropertyValue(name).trim() || fallback;
  const dark = document.documentElement.dataset.theme !== "light";
  return {
    background: read("--lm-terminal-bg", dark ? "#141414" : "#f9f9f9"),
    foreground: read("--lm-terminal-fg", dark ? "#e6e6e6" : "#1b1b1b"),
    cursor: read("--lm-terminal-cursor", "#0067c0"),
    selectionBackground: "rgba(120, 160, 255, 0.32)",
  };
}

function TerminalView({ sessionId, visible, themeKey, onAttention }: ViewProps) {
  const t = useT();
  const hostRef = useRef<HTMLDivElement | null>(null);
  const termRef = useRef<Terminal | null>(null);
  const fitRef = useRef<FitAddon | null>(null);
  const socketRef = useRef<WebSocket | null>(null);

  useEffect(() => {
    const host = hostRef.current;
    if (!host) return;
    const term = new Terminal({
      fontFamily:
        '"Cascadia Mono", "Consolas", "Microsoft YaHei UI", monospace',
      fontSize: 12.5,
      lineHeight: 1.25,
      cursorBlink: true,
      scrollback: 5000,
      theme: terminalTheme(),
      allowProposedApi: true,
    });
    const fit = new FitAddon();
    term.loadAddon(fit);
    term.open(host);
    termRef.current = term;
    fitRef.current = fit;

    let disposed = false;
    const sendSize = () => {
      const socket = socketRef.current;
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "resize", cols: term.cols, rows: term.rows }));
      }
    };
    const refit = () => {
      if (disposed) return;
      try {
        fit.fit();
      } catch {
        /* hidden panes report 0×0 */
      }
      sendSize();
    };

    const socket = new WebSocket(wsUrl(`/ws/terminal/${sessionId}`));
    socketRef.current = socket;
    socket.onopen = () => refit();
    socket.onmessage = (event) => {
      try {
        const message = JSON.parse(String(event.data)) as {
          type: string;
          data?: string;
          code?: number | null;
          attention?: unknown;
        };
        if (message.type === "attention" && message.attention) {
          onAttention?.(message.attention);
          return;
        }
        if (message.type === "output" && message.data) term.write(message.data);
        if (message.type === "exit") {
          term.write(`\r\n\x1b[2m[${t("进程已退出")}]\x1b[0m\r\n`);
        }
      } catch {
        /* ignore malformed frames */
      }
    };
    socket.onclose = () => {
      if (!disposed) term.write(`\r\n\x1b[2m[${t("连接已断开")}]\x1b[0m\r\n`);
    };

    const dataSub = term.onData((data) => {
      if (socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "input", data }));
      }
    });

    const observer = new ResizeObserver(() => refit());
    observer.observe(host);
    requestAnimationFrame(refit);

    return () => {
      disposed = true;
      observer.disconnect();
      dataSub.dispose();
      socket.close();
      term.dispose();
      termRef.current = null;
      fitRef.current = null;
      socketRef.current = null;
    };
  }, [sessionId]);

  useEffect(() => {
    const term = termRef.current;
    if (term) term.options.theme = terminalTheme();
  }, [themeKey]);

  useEffect(() => {
    if (!visible) return;
    const frame = requestAnimationFrame(() => {
      try {
        fitRef.current?.fit();
      } catch {
        /* noop */
      }
      termRef.current?.focus();
    });
    return () => cancelAnimationFrame(frame);
  }, [visible]);

  return <div ref={hostRef} className={`term-pane${visible ? "" : " is-hidden"}`} />;
}
