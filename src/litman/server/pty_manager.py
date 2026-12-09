"""Multi-tab Windows ConPTY sessions for the GUI terminal (V3.0-M1).

Each tab is a real pseudo-console (``pywinpty`` → ConPTY), so the embedded
CodeBuddy CLI sees a genuine TTY: colours, resize, Ctrl-C and the interactive
prompts all behave exactly as they do in ``Windows Terminal``.

Lifecycle rules that matter here:

* the reader runs on a daemon thread and hands chunks back to the event loop
  with ``call_soon_threadsafe`` — pywinpty's ``read`` is blocking;
* ``close_session`` terminates the child, joins the reader, and drops the entry,
  so the app can exit with zero orphaned ``powershell.exe``;
* ``close_all`` is wired to aiohttp ``on_cleanup`` *and* ``atexit`` for the case
  where the window is killed instead of closed.
"""

from __future__ import annotations

import asyncio
import atexit
import os
import signal
import threading
import time
import uuid
from pathlib import Path

from litman.portable import PortableConfig, effective_agents

from .skill_sync import bundled_skills_dir, sync_agent_skills
from litman.mcp.config_sync import sync_mcp_config

#: Kept for callers that predate the Wave-7 registry; ``TerminalManager.agents()``
#: is the live answer. ``powershell`` is always available, an agent only when
#: the config knows it.
SHELL_PRESET = "powershell"
DEFAULT_PRESET = "codebuddy"
PRESETS = (DEFAULT_PRESET, SHELL_PRESET)


def _ps_quote(value: str) -> str:
    """Single-quote for PowerShell: ``'`` is doubled, nothing else is special."""
    return "'%s'" % str(value).replace("'", "''")


def _command_usable(command: str) -> bool:
    """Whether an agent command is worth handing to PowerShell at all.

    A bare name (``codex``) is left to the shell: PATH lookup inside the tab is
    the same lookup Windows does, and its own error message is more useful than
    ours. An **explicit path** is different — the old CodeBuddy preset refused to
    launch a path that no longer existed, and silently printing "not recognized"
    later would turn a clear configuration mistake into a mystery.
    """
    text = str(command or "").strip()
    if not text:
        return False
    if not any(sep in text for sep in ("/", "\\")) and not Path(text).is_absolute():
        return True
    try:
        return Path(text).expanduser().is_file()
    except OSError:
        return False


SNAPSHOT_LIMIT = 200_000
READ_CHUNK = 4096
# Idle ConPTY keep-alive. ``read()`` returns "" once pywinpty has eaten it.
HEARTBEAT = "0011Ignore"
IDLE_TICK = 0.01


def _strip_heartbeat(chunk: str) -> str:
    """Drop the keep-alive marker, including when it is glued to real output."""
    if not chunk:
        return ""
    if HEARTBEAT not in chunk:
        return chunk
    return chunk.replace(HEARTBEAT, "")


class TerminalError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


class TerminalSession:
    """One ConPTY child plus its fan-out queues."""

    def __init__(self, sid: str, preset: str, title: str, process, loop,
                 on_output=None) -> None:
        self.id = sid
        self.preset = preset
        self.title = title
        self.process = process
        self._loop = loop
        self._subscribers: set[asyncio.Queue] = set()
        self._buffer: list[str] = []
        self._buffered = 0
        self._on_output = on_output
        self.closed = False
        self.exit_code: int | None = None
        self._thread = threading.Thread(target=self._pump, name="pty-%s" % sid,
                                        daemon=True)
        self._thread.start()

    # -- output ------------------------------------------------------------

    def _pump(self) -> None:
        while True:
            try:
                chunk = self.process.read(READ_CHUNK)
            except (EOFError, OSError, ValueError):
                break
            except Exception:  # noqa: BLE001 - a dying pseudoconsole must not kill the app
                break
            chunk = _strip_heartbeat(chunk)
            if not chunk:
                # pywinpty answers an idle ConPTY with a heartbeat frame and
                # strips it before returning, i.e. ``read()`` yields "" while the
                # child is perfectly alive. Breaking here killed the socket the
                # moment CodeBuddy went quiet ("[进程已退出]" on a live tab).
                # Only a real EOF or a dead process ends the pump.
                if not self._alive():
                    break
                time.sleep(IDLE_TICK)
                continue
            try:
                self._loop.call_soon_threadsafe(self._broadcast, chunk)
            except RuntimeError:
                break
        try:
            code = None if self.process.isalive() else self.process.exitstatus
        except Exception:  # noqa: BLE001
            code = None
        try:
            self._loop.call_soon_threadsafe(self._finish, code)
        except RuntimeError:
            pass

    def _alive(self) -> bool:
        try:
            return bool(self.process.isalive())
        except Exception:  # noqa: BLE001
            return False

    def _broadcast(self, chunk: str) -> None:
        self._buffer.append(chunk)
        self._buffered += len(chunk)
        while self._buffered > SNAPSHOT_LIMIT and len(self._buffer) > 1:
            self._buffered -= len(self._buffer.pop(0))
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(chunk)
            except asyncio.QueueFull:
                pass
        # An observer must never break the stream: a watcher that raises is a
        # missing notification, not a dead terminal.
        if self._on_output is not None:
            try:
                self._on_output(self.id, chunk)
            except Exception:  # noqa: BLE001
                pass

    def publish_event(self, event: dict) -> None:
        """Push an out-of-band JSON event to this tab's WebSocket subscribers."""
        try:
            self._loop.call_soon_threadsafe(self._deliver_event, event)
        except RuntimeError:
            pass

    def _deliver_event(self, event: dict) -> None:
        payload = {"type": "attention", "attention": event}
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def _finish(self, code) -> None:
        self.closed = True
        self.exit_code = code
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(None)
            except asyncio.QueueFull:
                pass

    def snapshot(self) -> str:
        return "".join(self._buffer)

    def subscribe(self, maxsize: int = 256) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    # -- input -------------------------------------------------------------

    def write(self, data: str) -> None:
        if data is None:
            return
        # A dead tab used to swallow input silently, which looked exactly like a
        # hung UI. The caller gets a stable code instead and can open a new tab.
        if self.closed:
            raise TerminalError("E_PTY_CLOSED", "session already exited")
        try:
            self.process.write(data)
        except (EOFError, OSError, ValueError) as exc:
            raise TerminalError("E_PTY_WRITE", str(exc)) from exc

    def resize(self, cols: int, rows: int) -> None:
        if self.closed:
            return
        try:
            self.process.setwinsize(rows, cols)
        except (EOFError, OSError, ValueError) as exc:
            raise TerminalError("E_PTY_RESIZE", str(exc)) from exc

    def describe(self) -> dict:
        return {
            "id": self.id,
            "preset": self.preset,
            "title": self.title,
            "pid": getattr(self.process, "pid", None),
            "closed": self.closed,
            "exit_code": self.exit_code,
        }

    # -- teardown ----------------------------------------------------------

    def terminate(self, timeout: float = 3.0) -> None:
        process = self.process
        try:
            if process.isalive():
                process.terminate()
        except Exception:  # noqa: BLE001
            pass

        if not self._wait_dead(process, timeout):
            # pywinpty's SIGINT path can miss a console-less child; SIGTERM maps
            # to TerminateProcess on Windows, so the tab never leaks a process.
            try:
                os.kill(int(process.pid), signal.SIGTERM)
            except (OSError, TypeError, ValueError):
                pass
            self._wait_dead(process, timeout)

        try:
            process.close()
        except Exception:  # noqa: BLE001
            pass
        # pywinpty's isalive() sets ``closed = True`` before close() runs, which
        # makes close() skip its socket teardown. Close both ends explicitly so
        # no ResourceWarning survives the tab.
        for attribute in ("fileobj", "_server"):
            handle = getattr(process, attribute, None)
            closer = getattr(handle, "close", None)
            if callable(closer):
                try:
                    closer()
                except Exception:  # noqa: BLE001
                    pass
        self._thread.join(timeout=timeout)
        self.closed = True

    @staticmethod
    def _wait_dead(process, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if not process.isalive():
                    return True
            except Exception:  # noqa: BLE001
                return True
            time.sleep(0.05)
        return False


def _which(command: str) -> str | None:
    from shutil import which
    return which(command)


class TerminalManager:
    """Owns every live tab for one server instance."""

    def __init__(self, portable_root: Path | str, config: PortableConfig | None = None,
                 *, spawn_factory=None, output_observer=None) -> None:
        self.portable_root = Path(portable_root).expanduser().resolve()
        self.config = config or PortableConfig()
        self._sessions: dict[str, TerminalSession] = {}
        self._lock = threading.Lock()
        self._spawn = spawn_factory or self._default_spawn
        self._observer = output_observer
        self._closed = False
        # V3.4 Wave 21: the outcome of the last `.mcp.json` merge, for diagnostics.
        self.mcp_sync_status: dict = {}
        atexit.register(self.close_all)

    def set_output_observer(self, observer) -> None:
        """Watch every tab's output in-process (used by the Stage-3 attention detector)."""
        self._observer = observer

    def _observe_output(self, sid: str, chunk: str) -> None:
        observer = self._observer
        if observer is None:
            return
        try:
            observer(sid, chunk)
        except Exception:  # noqa: BLE001 - a watcher must never break the terminal
            pass

    def broadcast_event(self, event: dict) -> None:
        """Push an out-of-band event (e.g. Stage-3 attention) to every open tab."""
        with self._lock:
            sessions = list(self._sessions.values())
        for session in sessions:
            session.publish_event(event)

    # -- presets -----------------------------------------------------------

    def _resolve_cwd(self, preferred: str = "") -> Path:
        for candidate in (preferred, str(self.config.campus_lit_dir or "")):
            if not candidate:
                continue
            try:
                path = Path(candidate).expanduser()
                if path.is_dir():
                    return path
            except OSError:
                continue
        return self.portable_root

    def agents(self) -> list:
        """Every agent engine the config knows about (built-in + custom)."""
        return effective_agents(self.config)

    def agent(self, agent_id: str) -> dict | None:
        wanted = str(agent_id or "").strip().casefold()
        for entry in self.agents():
            if entry["id"] == wanted:
                return entry
        return None

    def _skills_env(self, cwd: Path) -> dict:
        """The portable-skill contract a bundled skill may rely on (Wave 14).

        Every value is derived from ``portable_root`` / ``config`` / ``cwd``, so a
        skill never has to know where it is installed: the same instruction text
        works from a repo checkout, from ``dist/`` and from a USB root.
        """
        cli = self.portable_root / "litman-cli.exe"
        skills_dir = bundled_skills_dir(self.portable_root)
        return {
            "LITMAN_PORTABLE_ROOT": str(self.portable_root),
            "LITMAN_CLI": str(cli) if cli.is_file() else "litman-cli",
            "LITMAN_STAGING_DIR": str(cwd / "staging_browser"),
            # V3.2-W16: where `literature-discovery` writes candidates.json. A fixed
            # subdirectory of the portable root (not the session cwd) so an agent
            # started from any folder still hands off to the same inbox.
            "LITMAN_DISCOVERY_DIR": str(self.portable_root / "staging_discovery"),
            "LITMAN_MANIFEST_PATH": str(cwd / "unresolved.json"),
            "LITMAN_CHROME_PORT": str(int(self.config.campus_chrome_port)),
            "LITMAN_SKILLS_DIR": str(skills_dir) if skills_dir is not None else "",
        }

    def _environment(self, agent: dict | None = None, *,
                     cwd: Path | None = None) -> dict:
        env = dict(os.environ)
        inherited = set(env)
        config_dir = str(self.config.codebuddy_config_dir or "").strip()
        if config_dir:
            env.setdefault("CODEBUDDY_CONFIG_DIR", config_dir)
        if agent:
            # An explicit per-agent setting outranks the legacy CodeBuddy
            # default, but never outranks a value the user exported in their own
            # shell: the terminal is theirs before it is our child process.
            for key, value in (agent.get("env") or {}).items():
                if key in inherited:
                    continue
                env[key] = value
        env.setdefault("TERM", "xterm-256color")
        # Wave 14: the portable skill contract. ``setdefault`` on purpose — a user
        # who exported their own staging dir in the shell keeps it.
        cwd = cwd or self._resolve_cwd()
        for key, value in self._skills_env(cwd).items():
            if not value:
                continue  # no bundled skills dir: leave the variable alone
            env.setdefault(key, value)
        # Tells the in-terminal skill it is running under the GUI: the desktop
        # toast is our job, so it must not raise a second system notification.
        env["LITMAN_GUI_MANAGED"] = "1"
        return env

    def _plan(self, preset: str) -> tuple:
        """``(argv, cwd, title, notice)`` for the shell or any registered agent."""
        if preset == SHELL_PRESET:
            return ["powershell.exe", "-NoLogo"], self.portable_root, "PowerShell", None

        agent = self.agent(preset)
        if agent is None:
            return (["powershell.exe", "-NoLogo"], self.portable_root, "PowerShell",
                    "[litman] 未知的 Agent：%s，已回退到 PowerShell。\r\n" % preset)
        name = agent.get("name") or preset
        command = str(agent.get("effective_command") or "").strip()
        cwd = self._resolve_cwd(str(agent.get("cwd") or ""))
        if not _command_usable(command):
            return (["powershell.exe", "-NoLogo"], cwd, "PowerShell",
                    "[litman] 未找到 %s 命令：%s，已回退到 PowerShell。\r\n"
                    % (name, command or agent.get("id") or preset))
        pieces = ["& " + _ps_quote(command)]
        pieces.extend(_ps_quote(arg) for arg in (agent.get("args") or []))
        return (["powershell.exe", "-NoLogo", "-NoExit", "-Command", " ".join(pieces)],
                cwd, name, None)

    def _default_spawn(self, argv, cwd, env, cols, rows):
        import winpty  # imported lazily: the rest of the app works without it
        return winpty.PtyProcess.spawn(argv, cwd=str(cwd), env=env,
                                       dimensions=(rows, cols))

    # -- lifecycle ---------------------------------------------------------

    def _workspace_sync_target(self, cwd: Path | None) -> Path | None:
        """``cwd`` when it is a *different* directory from the portable root.

        Returning ``None`` for the same directory is what keeps the status shape
        backwards compatible: an agent that already runs in ``portable_root`` has
        exactly one config to sync, and ``workspace_sync`` never appears.
        """
        if cwd is None:
            return None
        try:
            here = Path(self.portable_root).resolve()
            there = Path(cwd).resolve()
        except OSError:
            return None
        return None if there == here else there

    def create_session(self, preset: str = DEFAULT_PRESET, cols: int = 120,
                       rows: int = 30) -> dict:
        preset = str(preset or DEFAULT_PRESET).strip().casefold()
        if preset != SHELL_PRESET and self.agent(preset) is None:
            raise TerminalError("E_PTY_PRESET", "unknown preset %r" % preset)
        cols = max(20, min(int(cols or 120), 500))
        rows = max(5, min(int(rows or 30), 300))
        if self._closed:
            raise TerminalError("E_PTY_CLOSED", "terminal manager is shut down")

        argv, cwd, title, notice = self._plan(preset)
        agent = self.agent(preset) if preset != SHELL_PRESET else None
        if preset != SHELL_PRESET:
            # Wave 14 zero-config: whatever agent the user opens, it must find the
            # bundled skills projected into *its* workspace. A read-only or
            # locked workspace must never stop the tab from opening, so a failed
            # projection is a missing convenience, not a spawn failure.
            try:
                sync_agent_skills(cwd, self.portable_root)
            except OSError:
                pass
            # V3.4 Wave 21: the same zero-config promise for the MCP server. A
            # corrupt .mcp.json is never overwritten; the status is kept so the
            # settings page can say exactly what happened.
            #
            # V3.6 Wave 25: a client discovers ``.mcp.json`` by looking at its own
            # working directory, so writing only into ``portable_root`` left every
            # agent started in a separate ``campus_lit_dir`` without the ``litman``
            # server — the prompt told it to use MCP tools that were never there.
            # Both directories are synced; the *entry* still points at
            # ``portable_root``, so "where the file is" and "what it serves" stay
            # two independent facts.
            try:
                self.mcp_sync_status = sync_mcp_config(self.portable_root)
                workspace = self._workspace_sync_target(cwd)
                if workspace is not None:
                    self.mcp_sync_status["workspace_sync"] = dict(
                        sync_mcp_config(self.portable_root, target_dir=workspace),
                        directory=str(workspace))
            except Exception as exc:  # noqa: BLE001 - a config write must not block a tab
                self.mcp_sync_status = {"ok": False, "written": False,
                                        "error": "E_MCP_CONFIG_SYNC",
                                        "detail": "%s: %s" % (type(exc).__name__, exc)}
        try:
            process = self._spawn(argv, cwd, self._environment(agent, cwd=cwd), cols, rows)
        except Exception as exc:  # noqa: BLE001
            raise TerminalError("E_PTY_SPAWN", "%s: %s" % (type(exc).__name__, exc)) from exc

        sid = uuid.uuid4().hex[:12]
        loop = asyncio.get_event_loop()
        session = TerminalSession(sid, preset, title, process, loop,
                                  on_output=self._observe_output)
        if notice:
            session._buffer.append(notice)
            session._buffered += len(notice)
        with self._lock:
            self._sessions[sid] = session
        return session.describe()

    def get(self, sid: str) -> TerminalSession | None:
        return self._sessions.get(sid)

    def list_sessions(self) -> list:
        with self._lock:
            return [session.describe() for session in self._sessions.values()]

    def write(self, sid: str, data: str) -> None:
        session = self._require(sid)
        session.write(data)

    def resize(self, sid: str, cols: int, rows: int) -> None:
        session = self._require(sid)
        session.resize(int(cols), int(rows))

    def snapshot(self, sid: str) -> str:
        return self._require(sid).snapshot()

    def close_session(self, sid: str) -> bool:
        with self._lock:
            session = self._sessions.pop(sid, None)
        if session is None:
            return False
        session.terminate()
        return True

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._closed = True
        for session in sessions:
            session.terminate()

    def _require(self, sid: str) -> TerminalSession:
        session = self._sessions.get(sid)
        if session is None:
            raise TerminalError("E_PTY_UNKNOWN", "no terminal session %r" % sid)
        return session
