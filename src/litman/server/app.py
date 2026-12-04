"""aiohttp application for the literature-manager desktop shell (V3.0-M1).

Everything is loopback: the app is bound to ``127.0.0.1:0`` by
:func:`start_server`, and no handler reaches the network. The GUI's data access
goes through :func:`litman.server.db_access.short_db`, so the portable DB lock is
held only for the duration of a request.
"""

from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import sys
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from litman import __version__
from litman.portable import (
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
    save_config,
)
from . import db_access
from .auth import CSP_POLICY, AccessGuard, inject_token, make_middleware
from .library_api import add_routes as add_library_routes
from .pipeline_manager import PIPELINE, PipelineManager, add_routes as add_pipeline_routes
from .pty_manager import TerminalError, TerminalManager
from .review_sources_api import add_routes as add_review_source_routes
from .stage3_bridge import Stage3Bridge, add_routes as add_stage3_routes
from .themes import ThemeError, ThemeRegistry, themes_root

UI_SETTING_KEYS = (
    "ui_theme",
    "ui_terminal_dock",
    "codebuddy_cli_path",
    "codebuddy_config_dir",
    "campus_lit_dir",
    "campus_chrome_port",
    "ui_stage3_notifications",
)

GUARD = web.AppKey("guard", AccessGuard)
PORTABLE_ROOT = web.AppKey("portable_root", Path)
WEB_DIR = web.AppKey("web_dir", object)
THEMES = web.AppKey("themes", ThemeRegistry)
TERMINALS = web.AppKey("terminals", TerminalManager)

_MIME_OVERRIDES = {
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
}


def _json(payload: dict, status: int = 200, *, cache: bool = False) -> web.Response:
    headers = {"Cache-Control": "no-store"} if not cache else {}
    return web.json_response(payload, status=status, headers=headers)


async def _read_json(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise web.HTTPBadRequest(text=json.dumps(
            {"ok": False, "error": "E_BAD_JSON"}, ensure_ascii=False),
            content_type="application/json") from None
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text=json.dumps(
            {"ok": False, "error": "E_BAD_JSON"}, ensure_ascii=False),
            content_type="application/json")
    return payload


class ServerHandle:
    """A running loopback server: runner + guard + port + owned PTY tabs."""

    def __init__(self, runner: web.AppRunner, guard: AccessGuard, port: int,
                 app: web.Application) -> None:
        self.runner = runner
        self.guard = guard
        self.port = port
        self.app = app
        self._closed = False

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/" % self.port

    @property
    def token(self) -> str:
        return self.guard.token

    @property
    def terminals(self) -> TerminalManager:
        return self.app[TERMINALS]

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.app[TERMINALS].close_all()
        finally:
            await self.runner.cleanup()


def create_app(portable_root: Path | str, web_dir: Path | str | None = None, *,
               guard: AccessGuard | None = None,
               config: PortableConfig | None = None,
               terminal_manager: TerminalManager | None = None,
               pipeline_manager: PipelineManager | None = None,
               stage3_bridge: Stage3Bridge | None = None,
               opener=None,
               env_refresher=None) -> web.Application:
    """Build the application. The caller binds it (see :func:`start_server`).

    ``pipeline_manager`` / ``stage3_bridge`` exist so tests can inject a fake
    discovery, a fake executor and a fake Chrome launcher: the whole Stage-1/2/3
    surface stays offline and deterministic. ``opener`` does the same for the two
    "open with the OS" buttons — an offline test must never spawn a PDF reader.
    ``env_refresher`` replaces the Windows registry reader used by
    ``GET /api/sources?refresh_env=1``; it must be injected here rather than
    written onto a frozen ``web.Application``.
    """
    root = Path(portable_root).expanduser().resolve()
    paths = init_portable_root(root)
    if config is None:
        try:
            config = load_config(paths)
        except PortableError:
            config = PortableConfig()

    guard = guard or AccessGuard()
    app = web.Application(middlewares=[make_middleware(guard)])
    app[GUARD] = guard
    app[PORTABLE_ROOT] = root
    app[WEB_DIR] = Path(web_dir).expanduser().resolve() if web_dir else None
    app[THEMES] = ThemeRegistry(root)
    terminals = terminal_manager or TerminalManager(root, config)
    app[TERMINALS] = terminals
    pipeline = pipeline_manager or PipelineManager(root, config=config)
    bridge = stage3_bridge or Stage3Bridge(root, terminal_manager=terminals)
    # The bridge watches terminal output for [LM_ATTENTION] markers; wiring it
    # here keeps the PTY layer free of any Stage-3 knowledge.
    observer = getattr(bridge, "observe_terminal_output", None)
    setter = getattr(terminals, "set_output_observer", None)
    if callable(observer) and callable(setter):
        setter(observer)

    r = app.router
    r.add_get("/api/health", _health)
    r.add_get("/api/overview", _overview)
    r.add_get("/api/themes", _themes_list)
    r.add_post("/api/themes/select", _themes_select)
    r.add_post("/api/themes/template", _themes_template)
    r.add_post("/api/themes/reload", _themes_reload)
    r.add_post("/api/themes/open-dir", _themes_open_dir)
    r.add_get("/api/settings/ui", _settings_get)
    r.add_patch("/api/settings/ui", _settings_patch)
    r.add_get("/api/terminal/sessions", _terminal_list)
    r.add_post("/api/terminal/sessions", _terminal_create)
    r.add_delete("/api/terminal/sessions/{sid}", _terminal_delete)
    r.add_get("/ws/terminal/{sid}", _ws_terminal)
    # Stage-1/2 (discover + live pipeline) and Stage-3 (browser bridge) routes.
    add_pipeline_routes(app, pipeline, guard)
    add_stage3_routes(app, bridge)

    def _sync_config(next_config: PortableConfig) -> None:
        """A settings save must reach the live managers, not just settings.json."""
        terminals.config = next_config
        pipeline.config = next_config

    # Stage-4 shell: library browsing / two-phase plans, review desk, sources.
    add_library_routes(app, root, opener=opener)
    add_review_source_routes(app, root, opener=opener, on_config=_sync_config,
                             env_refresher=env_refresher)
    r.add_get("/{tail:.*}", _static_or_index)

    async def _cleanup(_app: web.Application) -> None:
        _app[TERMINALS].close_all()
        await asyncio.to_thread(_app[PIPELINE].shutdown)

    app.on_cleanup.append(_cleanup)
    return app


# -- handlers ---------------------------------------------------------------


async def _health(request: web.Request) -> web.Response:
    app = request.app
    root = app[PORTABLE_ROOT]
    guard: AccessGuard = app[GUARD]
    themes: ThemeRegistry = app[THEMES]
    active = themes.active()
    return _json({
        "ok": True,
        "version": __version__,
        "portable_root": str(root),
        "web_dir": str(app[WEB_DIR] or ""),
        "db_locked": db_access.db_locked(root),
        "active_theme": active["id"],
        "theme_base": active["base"],
        "backdrop": active["backdrop"],
        "host": guard.host,
        "python": "%d.%d.%d" % sys.version_info[:3],
    })


async def _overview(request: web.Request) -> web.Response:
    payload = db_access.safe_overview(request.app[PORTABLE_ROOT])
    return _json(payload)


async def _themes_list(request: web.Request) -> web.Response:
    registry: ThemeRegistry = request.app[THEMES]
    active = registry.active()
    return _json({
        "ok": True,
        "active": active["id"],
        "base": active["base"],
        "backdrop": active["backdrop"],
        "themes": registry.summaries(),
        "theme": {
            "id": active["id"],
            "base": active["base"],
            "backdrop": active["backdrop"],
            "system_auto": bool(active.get("system_auto")),
            "tokens": active["tokens"],
            "tokens_dark": active.get("tokens_dark"),
            "css": active.get("css", ""),
        },
        "themes_dir": str(themes_root(request.app[PORTABLE_ROOT])),
    })


async def _themes_select(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    theme_id = str(payload.get("id") or "").strip()
    registry: ThemeRegistry = request.app[THEMES]
    try:
        theme = registry.select(theme_id)
    except ThemeError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    return _json({"ok": True, "theme": {"id": theme["id"], "name": theme["name"],
                                        "base": theme["base"],
                                        "backdrop": theme["backdrop"],
                                        "tokens": theme["tokens"],
                                        "tokens_dark": theme.get("tokens_dark"),
                                        "system_auto": bool(theme.get("system_auto")),
                                        "css": theme.get("css", "")}})


async def _themes_template(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    registry: ThemeRegistry = request.app[THEMES]
    try:
        directory = registry.export_template(str(payload.get("id") or "custom-win11-sample"))
    except ThemeError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    registry.reload()
    return _json({"ok": True, "path": str(directory)})


async def _themes_reload(request: web.Request) -> web.Response:
    registry: ThemeRegistry = request.app[THEMES]
    themes = registry.reload()
    return _json({"ok": True, "active": registry.active()["id"], "themes": themes})


async def _themes_open_dir(request: web.Request) -> web.Response:
    directory = themes_root(request.app[PORTABLE_ROOT])
    directory.mkdir(parents=True, exist_ok=True)
    try:
        if sys.platform == "win32":
            os.startfile(str(directory))  # noqa: S606 - local folder, user-initiated
        elif sys.platform == "darwin":
            import subprocess
            subprocess.Popen(["open", str(directory)])  # noqa: S603,S607
        else:
            import subprocess
            subprocess.Popen(["xdg-open", str(directory)])  # noqa: S603,S607
    except (OSError, RuntimeError) as exc:
        return _json({"ok": False, "error": "E_OPEN_DIR", "detail": str(exc),
                      "path": str(directory)}, 500)
    return _json({"ok": True, "path": str(directory)})


async def _settings_get(request: web.Request) -> web.Response:
    paths = init_portable_root(request.app[PORTABLE_ROOT])
    config = load_config(paths)
    return _json({"ok": True, "settings": {key: getattr(config, key)
                                           for key in UI_SETTING_KEYS}})


async def _settings_patch(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    if not isinstance(payload, dict) or not payload:
        return _json({"ok": False, "error": "E_BAD_JSON"}, 400)
    unknown = [key for key in payload if key not in UI_SETTING_KEYS]
    if unknown:
        return _json({"ok": False, "error": "E_UNKNOWN_FIELD",
                      "detail": ", ".join(sorted(unknown))}, 400)
    paths = init_portable_root(request.app[PORTABLE_ROOT])
    config = load_config(paths)
    for key, value in payload.items():
        setattr(config, key, value)
    try:
        config.validate()
        save_config(paths, config)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    request.app[TERMINALS].config = config
    request.app[PIPELINE].config = config
    registry: ThemeRegistry = request.app[THEMES]
    return _json({"ok": True,
                  "settings": {key: getattr(config, key) for key in UI_SETTING_KEYS},
                  "active": registry.active()["id"]})


async def _terminal_list(request: web.Request) -> web.Response:
    manager: TerminalManager = request.app[TERMINALS]
    return _json({"ok": True, "sessions": manager.list_sessions(),
                  "presets": ["codebuddy", "powershell"]})


async def _terminal_create(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    manager: TerminalManager = request.app[TERMINALS]
    try:
        session = manager.create_session(
            preset=str(payload.get("preset") or "codebuddy"),
            cols=int(payload.get("cols") or 120),
            rows=int(payload.get("rows") or 30))
    except TerminalError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    return _json({"ok": True, "session": session}, 201)


async def _terminal_delete(request: web.Request) -> web.Response:
    manager: TerminalManager = request.app[TERMINALS]
    closed = manager.close_session(request.match_info["sid"])
    if not closed:
        return _json({"ok": False, "error": "E_PTY_UNKNOWN"}, 404)
    return _json({"ok": True})


async def _ws_terminal(request: web.Request) -> web.StreamResponse:
    guard: AccessGuard = request.app[GUARD]
    manager: TerminalManager = request.app[TERMINALS]
    # Both checks happen before prepare(): a rejected handshake must not upgrade.
    if not guard.token_ok(request.query.get("token")):
        return _json({"ok": False, "error": "E_ACCESS_DENIED", "detail": "bad token"}, 403)
    if not guard.origin_ok(request.headers.get("Origin")):
        return _json({"ok": False, "error": "E_ACCESS_DENIED", "detail": "bad origin"}, 403)

    session = manager.get(request.match_info["sid"])
    if session is None:
        return _json({"ok": False, "error": "E_PTY_UNKNOWN"}, 404)

    ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=1 << 20)
    await ws.prepare(request)
    await ws.send_json({"type": "ready", "id": session.id, "title": session.title,
                        "preset": session.preset, "pid": getattr(session.process, "pid", None)})
    backlog = session.snapshot()
    if backlog:
        await ws.send_json({"type": "output", "data": backlog})
    if session.closed:
        await ws.send_json({"type": "exit", "code": session.exit_code})
        await ws.close()
        return ws

    queue = session.subscribe()

    async def _pump() -> None:
        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    await ws.send_json({"type": "exit", "code": session.exit_code})
                    await ws.close()
                    return
                if isinstance(chunk, dict):
                    # Out-of-band event queued by TerminalSession.publish_event.
                    await ws.send_json(chunk)
                    continue
                await ws.send_json({"type": "output", "data": chunk})
        except (asyncio.CancelledError, ConnectionResetError, RuntimeError):
            return

    pump = asyncio.create_task(_pump())
    try:
        async for message in ws:
            if message.type == WSMsgType.TEXT:
                try:
                    command = json.loads(message.data)
                except ValueError:
                    continue
                if not isinstance(command, dict):
                    continue
                kind = command.get("type")
                try:
                    if kind == "input":
                        manager.write(session.id, str(command.get("data") or ""))
                    elif kind == "resize":
                        manager.resize(session.id, int(command.get("cols") or 120),
                                       int(command.get("rows") or 30))
                except (TerminalError, ValueError):
                    continue
            elif message.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                break
    finally:
        pump.cancel()
        session.unsubscribe(queue)
    return ws


# -- static files -----------------------------------------------------------


def _index_html(web_dir: Path | None) -> str:
    if web_dir is not None:
        candidate = web_dir / "index.html"
        try:
            if candidate.is_file():
                return candidate.read_text(encoding="utf-8")
        except OSError:
            pass
    return (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        "<title>LiteratureManager</title></head><body>"
        "<h1>LiteratureManager</h1>"
        "<p>尚未构建前端：请在 <code>ui/</code> 下执行 <code>npm install &amp;&amp; npm run build</code>，"
        "或用 <code>--web-dir</code> 指定构建产物目录。</p>"
        "</body></html>"
    )


async def _static_or_index(request: web.Request) -> web.StreamResponse:
    web_dir: Path | None = request.app[WEB_DIR]
    tail = request.match_info.get("tail", "")
    if web_dir is not None and tail:
        candidate = (web_dir / tail).resolve()
        try:
            inside = candidate.is_relative_to(web_dir.resolve())
        except AttributeError:  # pragma: no cover - Python < 3.9
            inside = str(candidate).startswith(str(web_dir.resolve()))
        if inside and candidate.is_file():
            return _file_response(candidate)

    html = inject_token(_index_html(web_dir), request.app[GUARD].token)
    return web.Response(text=html, content_type="text/html", charset="utf-8",
                        headers={"Cache-Control": "no-store",
                                 "Content-Security-Policy": CSP_POLICY,
                                 "X-Content-Type-Options": "nosniff",
                                 "Referrer-Policy": "no-referrer",
                                 "X-Frame-Options": "DENY"})


def _file_response(path: Path) -> web.StreamResponse:
    suffix = path.suffix.lower()
    content_type = _MIME_OVERRIDES.get(suffix) or mimetypes.guess_type(str(path))[0] \
        or "application/octet-stream"
    cache = "public, max-age=31536000, immutable" if "/assets/" in path.as_posix() \
        else "no-cache"
    return web.FileResponse(path, headers={"Cache-Control": cache,
                                           "Content-Security-Policy": CSP_POLICY,
                                           "X-Content-Type-Options": "nosniff"})


# -- startup ----------------------------------------------------------------


async def start_server(portable_root: Path | str, web_dir: Path | str | None = None,
                       port: int = 0, *, token: str | None = None,
                       config: PortableConfig | None = None,
                       terminal_manager: TerminalManager | None = None,
                       pipeline_manager: PipelineManager | None = None,
                       stage3_bridge: Stage3Bridge | None = None,
                       opener=None, env_refresher=None) -> ServerHandle:
    """Bind ``127.0.0.1:<port>`` (``port=0`` → random free port) and return a handle."""
    guard = AccessGuard(token)
    app = create_app(portable_root, web_dir, guard=guard, config=config,
                     terminal_manager=terminal_manager,
                     pipeline_manager=pipeline_manager, stage3_bridge=stage3_bridge,
                     opener=opener, env_refresher=env_refresher)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    bound = runner.addresses[0][1]
    guard.bind(bound)
    return ServerHandle(runner, guard, bound, app)


def main(argv: list | None = None) -> int:  # pragma: no cover - debug helper
    """``python -m litman.server``: serve with a printed URL (dev only)."""
    import argparse

    from litman.portable import default_portable_root

    parser = argparse.ArgumentParser(prog="litman.server")
    parser.add_argument("--portable-root", default=str(default_portable_root()))
    parser.add_argument("--web-dir", default=str(Path(__file__).resolve().parents[3] / "ui" / "dist"))
    parser.add_argument("--port", type=int, default=0)
    args = parser.parse_args(argv)

    async def _run() -> None:
        handle = await start_server(args.portable_root, args.web_dir, args.port)
        print(handle.url)
        try:
            await asyncio.Event().wait()
        finally:
            await handle.aclose()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
