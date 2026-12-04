import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from "react";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import { Plus, SquareTerminal, X } from "lucide-react";
import { api, wsUrl } from "../api";
import type { TerminalSession } from "../types";

export interface TerminalHandle {
  /** Reveal the dock, reuse (or create) a CodeBuddy tab, and type a prompt. */
  openAndRunCodeBuddy: (prompt?: string) => Promise<string | null>;
}

interface DockProps {
  open: boolean;
  dock: "bottom" | "right";
  onDockChange: (dock: "bottom" | "right") => void;
  onClose: () => void;
  onRequestOpen: () => void;
  themeKey: string;
  onNotice: (text: string) => void;
}

interface Tab {
  id: string;
  preset: "codebuddy" | "powershell";
  title: string;
  pid: number | null;
}

type Dock = "bottom" | "right";

const SIZE_KEYS: Record<Dock, string> = {
  bottom: "lm.terminal.size.bottom",
  right: "lm.terminal.size.right",
};

const DEFAULT_SIZE: Record<Dock, number> = { bottom: 260, right: 440 };

function loadSize(dock: Dock): number {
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
  const { open, dock, onDockChange, onClose, onRequestOpen, themeKey, onNotice } = props;
  const [tabs, setTabs] = useState<Tab[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [sizes, setSizes] = useState<Record<Dock, number>>(() => ({
    bottom: loadSize("bottom"),
    right: loadSize("right"),
  }));
  const [dragging, setDragging] = useState(false);
  const tabsRef = useRef<Tab[]>([]);

  const size = sizes[dock];

  useEffect(() => {
    tabsRef.current = tabs;
  }, [tabs]);

  useEffect(() => {
    localStorage.setItem(SIZE_KEYS.bottom, String(Math.round(sizes.bottom)));
    localStorage.setItem(SIZE_KEYS.right, String(Math.round(sizes.right)));
  }, [sizes]);

  const createSession = useCallback(
    async (preset: "codebuddy" | "powershell"): Promise<Tab | null> => {
      setBusy(true);
      try {
        const payload = await api.post<{ ok: boolean; session: TerminalSession }>(
          "/api/terminal/sessions",
          { preset, cols: 120, rows: 30 },
        );
        const session = payload.session;
        const tab: Tab = {
          id: session.id,
          preset,
          title: session.title,
          pid: session.pid,
        };
        setTabs((current) => [...current, tab]);
        setActiveId(session.id);
        return tab;
      } catch (error) {
        onNotice(error instanceof Error ? error.message : "终端启动失败");
        return null;
      } finally {
        setBusy(false);
      }
    },
    [onNotice],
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
      openAndRunCodeBuddy: async (prompt?: string) => {
        onRequestOpen();
        let target = tabsRef.current.find((tab) => tab.preset === "codebuddy") ?? null;
        if (!target) target = await createSession("codebuddy");
        if (!target) return null;
        setActiveId(target.id);
        if (prompt) {
          try {
            await api.post(`/api/terminal/sessions/${target.id}/input`, {
              data: prompt.endsWith("\r") ? prompt : `${prompt}\r`,
            });
          } catch (error) {
            onNotice(error instanceof Error ? error.message : "终端写入失败");
            return null;
          }
        }
        return target.id;
      },
    }),
    [createSession, onNotice, onRequestOpen],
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
      <div className="terminal-bar">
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
                title="关闭标签"
                onClick={(event) => {
                  event.stopPropagation();
                  void closeTab(tab.id);
                }}
              >
                <X size={12} />
              </button>
            </span>
          ))}
          <button
            className="btn subtle term-new"
            disabled={busy}
            onClick={() => void createSession("codebuddy")}
            title="新建 CodeBuddy 标签"
          >
            <Plus size={12} /> CodeBuddy
          </button>
          <button
            className="btn subtle term-new"
            disabled={busy}
            onClick={() => void createSession("powershell")}
            title="新建 PowerShell 标签"
          >
            <Plus size={12} /> PowerShell
          </button>
        </div>
        <div className="terminal-actions">
          {active?.pid ? <span className="term-status">PID {active.pid}</span> : null}
          <button
            className="icon-btn term-icon"
            title={dock === "bottom" ? "停靠到右侧" : "停靠到底部"}
            onClick={() => onDockChange(dock === "bottom" ? "right" : "bottom")}
          >
            {dock === "bottom" ? <ArrowIcon to="right" /> : <ArrowIcon to="bottom" />}
          </button>
          <button
            className="icon-btn term-icon"
            title="隐藏终端 (Ctrl+`)"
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
              <SquareTerminal size={20} />
              <div className="hint-inline">Ctrl + ` 随时唤出</div>
              <div className="toolbar">
                <button className="btn" onClick={() => void createSession("codebuddy")} disabled={busy}>
                  <Plus size={13} /> CodeBuddy
                </button>
                <button className="btn" onClick={() => void createSession("powershell")} disabled={busy}>
                  <Plus size={13} /> PowerShell
                </button>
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
          />
        ))}
      </div>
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

function TerminalView({ sessionId, visible, themeKey }: ViewProps) {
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
        };
        if (message.type === "output" && message.data) term.write(message.data);
        if (message.type === "exit") {
          term.write("\r\n\x1b[2m[进程已退出]\x1b[0m\r\n");
        }
      } catch {
        /* ignore malformed frames */
      }
    };
    socket.onclose = () => {
      if (!disposed) term.write("\r\n\x1b[2m[连接已断开]\x1b[0m\r\n");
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
