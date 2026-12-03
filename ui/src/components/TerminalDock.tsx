import { useCallback, useEffect, useRef, useState } from "react";
import { FitAddon } from "@xterm/addon-fit";
import { Terminal } from "@xterm/xterm";
import { Plus, SquareTerminal, X } from "lucide-react";
import { api, wsUrl } from "../api";
import type { TerminalSession } from "../types";

interface DockProps {
  open: boolean;
  dock: "bottom" | "right";
  onDockChange: (dock: "bottom" | "right") => void;
  onClose: () => void;
  themeKey: string;
  onNotice: (text: string) => void;
}

interface Tab {
  id: string;
  preset: "codebuddy" | "powershell";
  title: string;
  pid: number | null;
}

const SIZE_KEY = "lm.terminal.size";

export default function TerminalDock(props: DockProps) {
  const { open, dock, onDockChange, onClose, themeKey, onNotice } = props;
  const [tabs, setTabs] = useState<Tab[]>([]);
  const [activeId, setActiveId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [size, setSize] = useState<number>(() => {
    const stored = Number(localStorage.getItem(SIZE_KEY));
    return Number.isFinite(stored) && stored > 120 ? stored : 260;
  });
  const [dragging, setDragging] = useState(false);
  const dragRef = useRef<{ start: number; base: number } | null>(null);

  const spawn = useCallback(
    async (preset: "codebuddy" | "powershell") => {
      setBusy(true);
      try {
        const payload = await api.post<{ ok: boolean; session: TerminalSession }>(
          "/api/terminal/sessions",
          { preset, cols: 120, rows: 30 },
        );
        const session = payload.session;
        setTabs((current) => [
          ...current,
          { id: session.id, preset, title: session.title, pid: session.pid },
        ]);
        setActiveId(session.id);
      } catch (error) {
        onNotice(error instanceof Error ? error.message : "终端启动失败");
      } finally {
        setBusy(false);
      }
    },
    [onNotice],
  );

  const closeTab = useCallback(
    async (id: string) => {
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
    },
    [],
  );

  useEffect(() => {
    localStorage.setItem(SIZE_KEY, String(Math.round(size)));
  }, [size]);

  useEffect(() => {
    if (!dragging) return;
    const onMove = (event: PointerEvent) => {
      const base = dragRef.current;
      if (!base) return;
      const delta =
        dock === "bottom" ? base.start - event.clientY : base.start - event.clientX;
      const next = Math.min(Math.max(base.base + delta, 140), window.innerHeight - 200);
      setSize(next);
    };
    const stop = () => setDragging(false);
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", stop);
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", stop);
    };
  }, [dragging, dock]);

  const active = tabs.find((tab) => tab.id === activeId) ?? null;

  return (
    <div
      className={`terminal dock-${dock}${open ? "" : " is-hidden"}`}
      style={dock === "bottom" ? { height: size } : { width: size }}
    >
      <div
        className="resizer"
        role="separator"
        aria-orientation={dock === "bottom" ? "horizontal" : "vertical"}
        onPointerDown={(event) => {
          dragRef.current = {
            start: dock === "bottom" ? event.clientY : event.clientX,
            base: size,
          };
          setDragging(true);
        }}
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
            className="btn subtle"
            style={{ height: 24, padding: "0 8px", fontSize: 12 }}
            disabled={busy}
            onClick={() => void spawn("codebuddy")}
            title="新建 CodeBuddy 标签"
          >
            <Plus size={12} /> CodeBuddy
          </button>
          <button
            className="btn subtle"
            style={{ height: 24, padding: "0 8px", fontSize: 12 }}
            disabled={busy}
            onClick={() => void spawn("powershell")}
            title="新建 PowerShell 标签"
          >
            <Plus size={12} /> PowerShell
          </button>
        </div>
        <div className="terminal-actions">
          {active?.pid ? <span className="term-status">PID {active.pid}</span> : null}
          <button
            className="icon-btn"
            style={{ width: 26, height: 26 }}
            title={dock === "bottom" ? "停靠到右侧" : "停靠到底部"}
            onClick={() => onDockChange(dock === "bottom" ? "right" : "bottom")}
          >
            {dock === "bottom" ? <ArrowIcon to="right" /> : <ArrowIcon to="bottom" />}
          </button>
          <button
            className="icon-btn"
            style={{ width: 26, height: 26 }}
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
                <button className="btn" onClick={() => void spawn("codebuddy")} disabled={busy}>
                  <Plus size={13} /> CodeBuddy
                </button>
                <button className="btn" onClick={() => void spawn("powershell")} disabled={busy}>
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
}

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
