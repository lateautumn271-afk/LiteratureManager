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
import subprocess
import sys
from pathlib import Path

from aiohttp import web

from litman.portable import PortableConfig, PortableError, init_portable_root, load_config

from . import db_access
from .pty_manager import TerminalError, TerminalManager

STAGE3 = web.AppKey("stage3", object)

CHROME_PROBE_TIMEOUT = 0.25
MAX_TERMINAL_INPUT = 16 * 1024
STAGING_DIRNAME = "staging_browser"
MANIFEST_FILENAME = "unresolved.json"
CHROME_SCRIPT = "start-campus-chrome.ps1"
FORBIDDEN_CHROME_PORTS = (9222,)


class BridgeInputError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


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


def _default_launch(script: Path) -> None:
    """Start the campus Chrome script detached, with a visible Chrome window."""
    flags = 0
    if sys.platform == "win32":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    subprocess.Popen(  # noqa: S603,S607 - fixed argv, user-supplied local script
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)],
        cwd=str(script.parent), creationflags=flags, close_fds=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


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
                 chrome_probe=None, chrome_launcher=None) -> None:
        self.root = Path(portable_root).expanduser().resolve()
        self.terminals = terminal_manager
        self.probe = chrome_probe or _port_open
        self.launch = chrome_launcher or _default_launch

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
        return {
            "chrome_port": port,
            "chrome_running": running,
            "campus_lit_dir": str(campus),
            "campus_lit_dir_exists": campus.is_dir(),
            "staging_dir": str(staging),
            "staging_pdf_count": _pdf_count(staging),
            "manifest_path": str(manifest),
            "chrome_script": str(campus / CHROME_SCRIPT),
            "chrome_script_exists": (campus / CHROME_SCRIPT).is_file(),
        }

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
        script = Path(status["chrome_script"])
        if not script.is_file():
            return _json({"ok": False, "error": "E_CHROME_SCRIPT_MISSING",
                          "detail": str(script), "port": port}, 400)
        try:
            await asyncio.to_thread(self.launch, script)
        except (OSError, RuntimeError) as exc:
            return _json({"ok": False, "error": "E_CHROME_LAUNCH",
                          "detail": str(exc), "port": port}, 500)
        return _json({"ok": True, "already_running": False, "port": port,
                      "script": str(script)})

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
        try:
            self.terminals.write(sid, data)
        except TerminalError as exc:
            status = 404 if exc.code == "E_PTY_UNKNOWN" else 400
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, status)
        return _json({"ok": True, "session": sid, "bytes": len(data)})


def _status_safe(bridge: Stage3Bridge) -> dict:
    try:
        return bridge._status()
    except Exception:  # noqa: BLE001 - the panel must render even with a bad config
        return {"chrome_port": 9333, "chrome_running": False, "campus_lit_dir": "",
                "campus_lit_dir_exists": False, "staging_dir": "", "staging_pdf_count": 0,
                "manifest_path": "", "chrome_script": "", "chrome_script_exists": False}


def add_routes(app: web.Application, bridge: Stage3Bridge) -> None:
    app[STAGE3] = bridge
    router = app.router
    router.add_get("/api/stage3/unresolved", bridge.unresolved)
    router.add_post("/api/stage3/export", bridge.export)
    router.add_post("/api/stage3/launch-chrome", bridge.launch_chrome)
    router.add_post("/api/stage3/import", bridge.import_staging)
    router.add_post("/api/terminal/sessions/{sid}/input", bridge.terminal_input)
