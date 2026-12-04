"""Stage-3 browser bridge for the desktop shell (V3.0-M2).

Stage-2 can only reach what the network sources expose. Everything it could not
archive lands in the unresolved manifest; the user then fetches those PDFs
through the campus network in a real Chrome window, drops them into
``staging_browser``, and this bridge claims them back through
``import_manual_directory`` — the same code path the CLI already uses, so
``archive_verified`` stays the single writer of ``SUCCESS``.

Boundaries kept here:

* every handler opens the database through :func:`litman.server.db_access.short_db`
  and releases it before responding, so the embedded terminal can run
  ``export`` / ``manual-import`` at any moment;
* the Chrome probe only ever touches ``127.0.0.1:<campus_chrome_port>`` with a
  250 ms timeout — never a remote host, never port 9222;
* launching Chrome is an injected callable, so the whole module is testable with
  zero processes started.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import web

from litman.portable import PortableConfig, PortableError, init_portable_root, load_config

from . import db_access
from .pty_manager import TerminalError, TerminalManager

STAGE3 = web.AppKey("stage3", object)

CHROME_PROBE_TIMEOUT = 0.25
CHROME_READY_TIMEOUT = 10.0
CHROME_READY_POLL = 0.15
MAX_TERMINAL_INPUT = 16 * 1024
STAGING_DIRNAME = "staging_browser"
MANIFEST_FILENAME = "unresolved.json"
CHROME_SCRIPT = "start-campus-chrome.ps1"
CHROME_PROFILE_DIRNAME = "chrome-profile"
CHROME_LOG_FILENAME = "chrome-launch.log"
FORBIDDEN_CHROME_PORTS = (9222,)

# The terminal gate. CodeBuddy paints an Ink UI and a raw Windows console paints
# ``PS C:\...>``; both are recognised after the colour codes are stripped.
TERMINAL_READY_TIMEOUT = 12.0
TERMINAL_SUBMIT_DELAY = 0.18
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
PROMPT_PATTERNS = (
    re.compile(r"CodeBuddy[\s\S]{0,600}?>"),
    re.compile(r"PS [^\r\n]{0,600}>"),
)

# Where Chrome and Edge live when the campus script is not deployed.
BROWSER_CANDIDATES = (
    ("chrome", "chrome.exe", r"Google\Chrome\Application\chrome.exe"),
    ("edge", "msedge.exe", r"Microsoft\Edge\Application\msedge.exe"),
)
BROWSER_ROOTS = ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
APP_PATHS_KEY = r"Software\Microsoft\Windows\CurrentVersion\App Paths"
APP_PATHS_HIVES = ("HKEY_CURRENT_USER", "HKEY_LOCAL_MACHINE")


class BridgeInputError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


class ChromeLaunchError(RuntimeError):
    """Raised by a launcher that could not even spawn a process."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class ChromeLaunchPlan:
    """Everything a launcher needs, resolved before the process starts."""

    mode: str                       # "script" (campus .ps1) | "builtin" (direct exe)
    port: int
    profile_dir: Path
    download_dir: Path
    script: Path | None = None
    browser: Path | None = None
    family: str = ""

    def as_dict(self) -> dict:
        return {"mode": self.mode, "port": self.port,
                "script": str(self.script or ""), "browser": str(self.browser or ""),
                "browser_family": self.family,
                "profile_dir": str(self.profile_dir),
                "download_dir": str(self.download_dir)}


@dataclass
class LaunchHandle:
    """What a launcher hands back so readiness can be polled without guessing."""

    process: object | None = None
    log_path: Path | None = None
    extra: dict = field(default_factory=dict)

    def poll(self):
        if self.process is None:
            return None
        try:
            return self.process.poll()
        except Exception:  # noqa: BLE001 - a broken handle must not 500 the panel
            return None

    def log_tail(self, limit: int = 600) -> str:
        if self.log_path is None:
            return ""
        try:
            text = self.log_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return ""
        return text[-limit:]


def _truthy(value) -> bool:
    if value is True:
        return True
    if value is None or value is False:
        return False
    return str(value).strip().casefold() in ("1", "true", "yes", "on")


def _float_or(value, fallback: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(fallback)


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", text or "")


def prompt_ready(text: str) -> bool:
    cleaned = strip_ansi(text)
    return any(pattern.search(cleaned) for pattern in PROMPT_PATTERNS)


def _windows_creation_flags() -> int:
    """No console window, but a real process.

    ``DETACHED_PROCESS`` looks tempting and is silently fatal: PowerShell 5.1
    exits 0 without running a single line when it has no console, which is
    exactly the "clicked the button, nothing happened" bug this replaces.
    """
    if sys.platform != "win32":
        return 0
    return (getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))


def _app_paths_executable(exe_name: str) -> Path | None:
    """Read ``App Paths\\<exe>`` — the same lookup Windows' Run dialog uses."""
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:  # pragma: no cover - win32 always ships winreg
        return None
    for hive_name in APP_PATHS_HIVES:
        hive = getattr(winreg, hive_name, None)
        if hive is None:  # pragma: no cover - defensive
            continue
        try:
            with winreg.OpenKey(hive, "%s\\%s" % (APP_PATHS_KEY, exe_name)) as key:
                value, _kind = winreg.QueryValueEx(key, "")
        except OSError:
            continue
        candidate = Path(str(value).strip().strip('"'))
        if candidate.is_file():
            return candidate
    return None


def resolve_browser() -> tuple[str, Path] | None:
    """First installed Chrome, then Edge. ``None`` when neither exists."""
    for family, exe_name, relative in BROWSER_CANDIDATES:
        found = _app_paths_executable(exe_name)
        if found is not None:
            return family, found
        for root in BROWSER_ROOTS:
            base = (os.environ.get(root) or "").strip()
            if not base:
                continue
            candidate = Path(base) / relative
            try:
                if candidate.is_file():
                    return family, candidate
            except OSError:
                continue
    return None


def _section(payload: dict, key: str) -> dict:
    value = payload.get(key)
    if not isinstance(value, dict):
        value = {}
        payload[key] = value
    return value


def prepare_profile(profile_dir: Path, download_dir: Path) -> Path | None:
    """Seed ``Default/Preferences`` so PDFs land in staging and open externally.

    Chrome treats a fresh ``--user-data-dir`` as a brand-new install: it asks for
    a default browser, shows the welcome tab, and keeps PDFs inside the built-in
    viewer where the staging directory never sees them. Writing these keys before
    the first start removes all three surprises. A locked or unreadable profile
    is ignored on purpose — launching matters more than prettifying it.
    """
    prefs = profile_dir / "Default" / "Preferences"
    payload: dict = {}
    try:
        if prefs.is_file():
            loaded = json.loads(prefs.read_text(encoding="utf-8") or "{}")
            if isinstance(loaded, dict):
                payload = loaded
    except (OSError, ValueError):
        payload = {}
    download = _section(payload, "download")
    download["default_directory"] = str(download_dir)
    download["prompt_for_download"] = False
    download["directory_upgrade"] = True
    download["open_pdf_in_system_reader"] = True
    _section(payload, "savefile")["default_directory"] = str(download_dir)
    _section(payload, "plugins")["always_open_pdf_externally"] = True
    # Forced, not defaulted: a profile left behind by a killed Chrome keeps
    # exit_type="Crashed" and greets the user with a restore bubble.
    _section(payload, "profile")["exit_type"] = "Normal"
    try:
        prefs.parent.mkdir(parents=True, exist_ok=True)
        prefs.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        return None
    return prefs


def _default_launch(plan: ChromeLaunchPlan) -> LaunchHandle:
    """Start the campus script, or Chrome/Edge directly, and keep its log."""
    log_path = plan.profile_dir.parent / CHROME_LOG_FILENAME
    try:
        plan.profile_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        log_path = None

    if plan.mode == "script":
        script = Path(plan.script) if plan.script else Path("")
        argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(script), "-Port", str(plan.port)]
        cwd = str(script.parent) if str(script) else str(plan.profile_dir.parent)
    else:
        if plan.browser is None:  # pragma: no cover - the plan builder guarantees it
            raise ChromeLaunchError("E_CHROME_NO_BROWSER")
        prepare_profile(plan.profile_dir, plan.download_dir)
        argv = [
            str(plan.browser),
            "--remote-debugging-port=%d" % plan.port,
            "--remote-debugging-address=127.0.0.1",
            "--user-data-dir=%s" % plan.profile_dir,
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-features=Translate,MediaRouter",
            "--disable-background-networking",
            "about:blank",
        ]
        cwd = str(plan.profile_dir.parent)

    flags = _windows_creation_flags()
    try:
        if log_path is not None:
            with open(log_path, "wb") as log:
                process = subprocess.Popen(  # noqa: S603,S607 - fixed argv
                    argv, cwd=cwd, creationflags=flags, close_fds=True,
                    stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        else:  # pragma: no cover - only when the campus dir is unwritable
            process = subprocess.Popen(  # noqa: S603,S607
                argv, cwd=cwd, creationflags=flags, close_fds=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE)
    except OSError as exc:
        raise ChromeLaunchError("E_CHROME_LAUNCH", str(exc)) from exc
    return LaunchHandle(process=process, log_path=log_path,
                        extra={"argv": argv, "mode": plan.mode})


def _json(payload: dict, status: int = 200) -> web.Response:
    return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})


async def _read_json(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise BridgeInputError("E_BAD_JSON") from None
    if not isinstance(payload, dict):
        raise BridgeInputError("E_BAD_JSON")
    return payload


def _port_open(port: int, timeout: float = CHROME_PROBE_TIMEOUT) -> bool:
    """Loopback-only TCP probe. Nothing else is ever contacted."""
    import socket

    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except (OSError, ValueError):
        return False


def _pdf_count(directory: Path) -> int:
    try:
        return sum(1 for path in directory.glob("*.pdf") if path.is_file())
    except OSError:
        return 0


def stage3_prompt(*, manifest: Path, staging: Path, port: int) -> str:
    """The one-line instruction the terminal needs; no secrets, no URLs off-loopback."""
    return ("使用 campus-literature-download 技能，"
            "在校园网下用 Chrome 调试端口 127.0.0.1:%d 逐个打开 %s 里的 landing_url，"
            "把 PDF 存到 %s，文件名用 suggested_filename，完成后我点『批量校验归档』。"
            % (port, manifest, staging))


# --------------------------------------------------------------------------- #
# database helpers (always run off the event loop, always short-lived)
# --------------------------------------------------------------------------- #


def _config_for(root: Path) -> PortableConfig:
    paths = init_portable_root(root)
    try:
        return load_config(paths)
    except PortableError:
        return PortableConfig()


def _campus_dir(root: Path, config: PortableConfig) -> Path:
    raw = str(config.campus_lit_dir or "").strip()
    return Path(raw).expanduser() if raw else root


def _chrome_port(config: PortableConfig) -> int:
    port = int(config.campus_chrome_port or 9333)
    return 9333 if port in FORBIDDEN_CHROME_PORTS else port


def _resolve_job(database, selector, library_id: str | None) -> int | None:
    raw = str(selector or "").strip()
    if not raw or raw.casefold() == "latest":
        return database.get_latest_job_id(library_id=library_id)
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise BridgeInputError("E_JOB_SELECTOR", raw) from None


def _collect(root: Path, selector, library_id: str | None) -> dict:
    """Read the unresolved set for one job; lock is gone when this returns."""
    from litman.reporting import collect_unresolved

    with db_access.short_db(root) as database:
        job_id = _resolve_job(database, selector, library_id)
        if job_id is None:
            return {"job_id": None, "library_id": library_id, "total_items": 0,
                    "unresolved_count": 0, "success_rows": 0, "items": []}
        return collect_unresolved(database, int(job_id))


# --------------------------------------------------------------------------- #
# the bridge
# --------------------------------------------------------------------------- #


class Stage3Bridge:
    def __init__(self, portable_root: Path | str, *,
                 terminal_manager: TerminalManager | None = None,
                 chrome_probe=None, chrome_launcher=None,
                 ready_timeout: float = CHROME_READY_TIMEOUT,
                 terminal_ready_timeout: float = TERMINAL_READY_TIMEOUT,
                 submit_delay: float = TERMINAL_SUBMIT_DELAY) -> None:
        self.root = Path(portable_root).expanduser().resolve()
        self.terminals = terminal_manager
        self.probe = chrome_probe or _port_open
        self.launch = chrome_launcher or _default_launch
        self.ready_timeout = float(ready_timeout)
        self.terminal_ready_timeout = float(terminal_ready_timeout)
        self.submit_delay = float(submit_delay)

    # -- shared state ------------------------------------------------------

    def _status(self) -> dict:
        config = _config_for(self.root)
        campus = _campus_dir(self.root, config)
        port = _chrome_port(config)
        staging = campus / STAGING_DIRNAME
        manifest = campus / MANIFEST_FILENAME
        try:
            running = bool(self.probe(port))
        except Exception:  # noqa: BLE001 - a broken probe must not 500 the panel
            running = False
        script = campus / CHROME_SCRIPT
        try:
            resolved = resolve_browser()
        except Exception:  # noqa: BLE001 - the panel renders even on a broken registry
            resolved = None
        return {
            "chrome_port": port,
            "chrome_running": running,
            "campus_lit_dir": str(campus),
            "campus_lit_dir_exists": campus.is_dir(),
            "staging_dir": str(staging),
            "staging_pdf_count": _pdf_count(staging),
            "manifest_path": str(manifest),
            "chrome_script": str(script),
            "chrome_script_exists": script.is_file(),
            "chrome_browser": str(resolved[1]) if resolved else "",
            "chrome_browser_family": resolved[0] if resolved else "",
            "chrome_profile_dir": str(campus / CHROME_PROFILE_DIRNAME),
        }

    def _plan(self, status: dict) -> ChromeLaunchPlan:
        campus = Path(status["campus_lit_dir"]) if status["campus_lit_dir"] else self.root
        port = int(status["chrome_port"])
        staging = Path(status["staging_dir"]) if status["staging_dir"] else campus / STAGING_DIRNAME
        script = Path(status["chrome_script"]) if status["chrome_script"] else None
        if script is not None and script.is_file():
            return ChromeLaunchPlan(mode="script", port=port, script=script,
                                    profile_dir=campus / CHROME_PROFILE_DIRNAME,
                                    download_dir=staging)
        resolved = resolve_browser()
        if resolved is None:
            raise BridgeInputError("E_CHROME_NO_BROWSER",
                                   "未找到 start-campus-chrome.ps1，也没找到 Chrome 或 Edge")
        family, executable = resolved
        return ChromeLaunchPlan(mode="builtin", port=port, browser=executable,
                                family=family, profile_dir=campus / CHROME_PROFILE_DIRNAME,
                                download_dir=staging)

    # -- handlers ----------------------------------------------------------

    async def unresolved(self, request: web.Request) -> web.Response:
        selector = request.query.get("job_id")
        library_id = (request.query.get("library_id") or "").strip() or None
        try:
            collected = await asyncio.to_thread(_collect, self.root, selector, library_id)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
        except db_access.DatabaseError as exc:
            status = 409 if exc.code == "E_DB_LOCKED" else 503
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
        except KeyError:
            return _json({"ok": False, "error": "E_JOB_MISSING"}, 400)
        return _json({"ok": True,
                      "job_id": collected["job_id"],
                      "library_id": collected["library_id"],
                      "unresolved_count": collected["unresolved_count"],
                      "total_items": collected["total_items"],
                      "items": collected["items"],
                      **_status_safe(self)})

    async def export(self, request: web.Request) -> web.Response:
        try:
            payload = await _read_json(request)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code}, 400)
        selector = payload.get("job_id")
        library_id = str(payload.get("library_id") or "").strip() or None
        status = _status_safe(self)
        output = str(payload.get("output_path") or "").strip()

        def _run() -> dict:
            from litman.reporting import export_unresolved_manifest

            with db_access.short_db(self.root) as database:
                job_id = _resolve_job(database, selector, library_id)
                if job_id is None:
                    raise BridgeInputError("E_JOB_MISSING", "还没有任何作业")
                target = Path(output).expanduser() if output else None
                if target is None:
                    campus = Path(status["campus_lit_dir"])
                    target = ((campus / MANIFEST_FILENAME) if campus.is_dir()
                              else self.root / "reports" / ("unresolved_job_%d.json" % job_id))
                return export_unresolved_manifest(database, int(job_id), target)

        try:
            result = await asyncio.to_thread(_run)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
        except db_access.DatabaseError as exc:
            status_code = 409 if exc.code == "E_DB_LOCKED" else 503
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status_code)
        except KeyError:
            return _json({"ok": False, "error": "E_JOB_MISSING"}, 400)
        except OSError as exc:
            return _json({"ok": False, "error": "E_EXPORT_IO", "detail": str(exc)}, 500)
        return _json({"ok": True, **result,
                      "prompt": stage3_prompt(manifest=Path(result["path"]),
                                              staging=Path(status["staging_dir"]),
                                              port=int(status["chrome_port"])),
                      "staging_dir": status["staging_dir"],
                      "staging_pdf_count": status["staging_pdf_count"],
                      "manifest_path": status["manifest_path"]})

    async def launch_chrome(self, request: web.Request) -> web.Response:
        status = _status_safe(self)
        port = int(status["chrome_port"])
        if status["chrome_running"]:
            return _json({"ok": True, "already_running": True, "port": port})
        try:
            plan = self._plan(status)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail,
                          "port": port}, 400)
        try:
            plan.download_dir.mkdir(parents=True, exist_ok=True)
            plan.profile_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return _json({"ok": False, "error": "E_CHROME_PROFILE",
                          "detail": str(exc), "port": port}, 500)
        try:
            handle = await asyncio.to_thread(self.launch, plan)
        except ChromeLaunchError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail,
                          "port": port}, 500)
        except (OSError, RuntimeError) as exc:
            return _json({"ok": False, "error": "E_CHROME_LAUNCH",
                          "detail": str(exc), "port": port}, 500)
        ready, waited, failure = await self._await_ready(port, handle)
        if failure is not None:
            return _json({"ok": False, "error": failure.code, "detail": failure.detail,
                          "port": port, "waited_ms": waited, **plan.as_dict()}, 500)
        return _json({"ok": True, "already_running": False, "port": port,
                      "ready": ready, "waited_ms": waited, **plan.as_dict()})

    async def _await_ready(self, port: int, handle, timeout: float | None = None):
        """Poll the debug port until Chrome answers; never return before it does.

        The old handler fired the process and replied 200 immediately, so the
        panel showed "started" while nothing was listening — the second half of
        the "启动 Chrome 无反应" bug report.
        """
        budget = self.ready_timeout if timeout is None else float(timeout)
        started = time.monotonic()
        deadline = started + max(0.0, budget)
        while True:
            try:
                if self.probe(port):
                    return True, int((time.monotonic() - started) * 1000), None
            except Exception:  # noqa: BLE001 - keep probing, a bad probe is not fatal
                pass
            code = handle.poll() if handle is not None else None
            if code not in (None, 0):
                tail = handle.log_tail() if handle is not None else ""
                return False, int((time.monotonic() - started) * 1000), BridgeInputError(
                    "E_CHROME_LAUNCH", tail or ("启动进程退出码 %s" % code))
            if time.monotonic() >= deadline:
                tail = handle.log_tail() if handle is not None else ""
                detail = "等待 %.0f 秒后 127.0.0.1:%d 仍无响应" % (budget, port)
                return False, int((time.monotonic() - started) * 1000), BridgeInputError(
                    "E_CHROME_NOT_READY", ("%s %s" % (detail, tail)).strip())
            await asyncio.sleep(CHROME_READY_POLL)

    async def import_staging(self, request: web.Request) -> web.Response:
        try:
            payload = await _read_json(request)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code}, 400)
        library_id = str(payload.get("library_id") or "").strip()
        if not library_id:
            return _json({"ok": False, "error": "E_LIBRARY_REQUIRED"}, 400)

        status = _status_safe(self)
        directory = Path(str(payload.get("dir") or status["staging_dir"])).expanduser()
        manifest = Path(str(payload.get("manifest") or status["manifest_path"])).expanduser()
        selector = payload.get("job_id")
        move_processed = bool(payload.get("move_processed", True))
        allow_single_page = bool(payload.get("allow_single_page", False))
        use_manifest = manifest.is_file()

        def _run() -> dict:
            from litman.archive import import_manual_directory

            with db_access.short_db(self.root) as database:
                job_id = None if use_manifest else _resolve_job(database, selector, None)
                return import_manual_directory(
                    database, directory, library_id, job_id=job_id,
                    manifest_path=manifest if use_manifest else None,
                    move_processed=move_processed,
                    allow_single_page=allow_single_page)

        try:
            result = await asyncio.to_thread(_run)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
        except db_access.DatabaseError as exc:
            code = 409 if exc.code == "E_DB_LOCKED" else 503
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, code)
        except Exception as exc:  # noqa: BLE001 - ArchiveError and friends carry codes
            code = getattr(exc, "code", "E_IMPORT_FAILED")
            return _json({"ok": False, "error": code, "detail": str(exc)}, 400)
        return _json({"ok": True, **result,
                      "staging_dir": str(directory),
                      "staging_pdf_count": _pdf_count(directory),
                      "used_manifest": use_manifest})

    async def terminal_input(self, request: web.Request) -> web.Response:
        if self.terminals is None:  # pragma: no cover - always injected by create_app
            return _json({"ok": False, "error": "E_PTY_DISABLED"}, 503)
        try:
            payload = await _read_json(request)
        except BridgeInputError as exc:
            return _json({"ok": False, "error": exc.code}, 400)
        data = payload.get("data")
        if not isinstance(data, str) or not data:
            return _json({"ok": False, "error": "E_BAD_INPUT"}, 400)
        if len(data) > MAX_TERMINAL_INPUT:
            return _json({"ok": False, "error": "E_INPUT_TOO_LARGE"}, 400)
        sid = request.match_info["sid"]

        # Legacy shape: a bare {data} write keeps working for the xterm socket path.
        wait_ready = _truthy(payload.get("wait_ready"))
        submit = _truthy(payload.get("submit"))
        if not wait_ready and not submit:
            try:
                self.terminals.write(sid, data)
            except TerminalError as exc:
                status = 404 if exc.code == "E_PTY_UNKNOWN" else 400
                return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
            return _json({"ok": True, "session": sid, "bytes": len(data)})

        try:
            result = await asyncio.to_thread(
                self._write_gated, sid, data,
                wait_ready=wait_ready,
                ready_timeout=_float_or(payload.get("ready_timeout"),
                                        self.terminal_ready_timeout),
                submit=submit,
                submit_delay=_float_or(payload.get("submit_delay"), self.submit_delay))
        except TerminalError as exc:
            status = {"E_PTY_UNKNOWN": 404, "E_PTY_CLOSED": 409}.get(exc.code, 400)
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
        return _json({"ok": True, "session": sid, "bytes": result.pop("bytes"), **result})

    # -- terminal gate (runs off the event loop: it blocks on purpose) -----

    def _write_gated(self, sid: str, data: str, *, wait_ready: bool,
                     ready_timeout: float, submit: bool, submit_delay: float) -> dict:
        session = self._live_session(sid)
        text = data.replace("\r\n", "\n")
        if submit:
            text = text.rstrip("\r\n").rstrip()

        ready, waited = False, 0
        if wait_ready:
            ready, waited = self._wait_for_prompt(session, ready_timeout)

        if submit:
            if text:
                session.write(text)
            if submit_delay > 0:
                # Ink/fzf style readers treat a chunked "text\r" as noise; the
                # trailing Enter has to arrive as its own keystroke.
                time.sleep(float(submit_delay))
            session.write("\r")
        else:
            session.write(data)
        return {"bytes": len(data), "ready": ready, "ready_waited_ms": waited,
                "submitted": submit}

    def _live_session(self, sid: str):
        getter = getattr(self.terminals, "get", None)
        session = getter(sid) if callable(getter) else None
        if session is None:
            raise TerminalError("E_PTY_UNKNOWN", "no terminal session %r" % sid)
        if getattr(session, "closed", False):
            raise TerminalError("E_PTY_CLOSED", "terminal %r already exited" % sid)
        return session

    def _wait_for_prompt(self, session, timeout: float) -> tuple[bool, int]:
        """Wait for a painted prompt, tolerating Ink's continuously redrawn UI."""
        started = time.monotonic()
        budget = max(0.0, float(timeout))
        deadline = started + budget
        matched_at: float | None = None
        previous: str | None = None
        while True:
            if getattr(session, "closed", False):
                raise TerminalError("E_PTY_CLOSED",
                                    "terminal exited while waiting for its prompt")
            text = strip_ansi(session.snapshot() or "")
            if prompt_ready(text):
                now = time.monotonic()
                if matched_at is None:
                    matched_at = now
                if (previous is not None and previous == text) or now - matched_at >= 0.5:
                    return True, int((now - started) * 1000)
                previous = text
            else:
                matched_at, previous = None, None
            if time.monotonic() >= deadline:
                # Best effort: an unfamiliar banner is not a reason to refuse the
                # prompt, it only means the caller cannot claim readiness.
                return False, int((time.monotonic() - started) * 1000)
            time.sleep(0.1)


def _status_safe(bridge: Stage3Bridge) -> dict:
    try:
        return bridge._status()
    except Exception:  # noqa: BLE001 - the panel must render even with a bad config
        return {"chrome_port": 9333, "chrome_running": False, "campus_lit_dir": "",
                "campus_lit_dir_exists": False, "staging_dir": "", "staging_pdf_count": 0,
                "manifest_path": "", "chrome_script": "", "chrome_script_exists": False,
                "chrome_browser": "", "chrome_browser_family": "",
                "chrome_profile_dir": ""}


def add_routes(app: web.Application, bridge: Stage3Bridge) -> None:
    app[STAGE3] = bridge
    router = app.router
    router.add_get("/api/stage3/unresolved", bridge.unresolved)
    router.add_post("/api/stage3/export", bridge.export)
    router.add_post("/api/stage3/launch-chrome", bridge.launch_chrome)
    router.add_post("/api/stage3/import", bridge.import_staging)
    router.add_post("/api/terminal/sessions/{sid}/input", bridge.terminal_input)
