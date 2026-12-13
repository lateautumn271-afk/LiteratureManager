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
import re
import shutil
import sqlite3
import sys
import threading
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from litman import __version__
from litman.db.database import DB_FILENAME
from litman.portable import (
    BUILTIN_AGENT_PRESETS,
    BUILTIN_DOWNLOADER_PRESETS,
    PortableConfig,
    PortableError,
    effective_agents,
    effective_downloaders,
    find_downloader,
    init_portable_root,
    load_config,
    normalize_agent_entry,
    normalize_downloader_entry,
    normalize_temp_max_mb,
    save_config,
    temp_max_mb,
)
from . import db_access
from .auth import CSP_POLICY, AccessGuard, inject_token, make_middleware
from .folder_picker import FolderPickerUnavailable, default_folder_picker, suggested_library_name
from .grobid_manager import GrobidManager, GrobidStartError
from .library_api import add_routes as add_library_routes
from .pipeline_manager import PIPELINE, PipelineManager, add_routes as add_pipeline_routes
from .pty_manager import TerminalError, TerminalManager
from .review_sources_api import add_routes as add_review_source_routes
from .skill_sync import list_bundled_skills
from .stage3_bridge import STAGE3, Stage3Bridge, add_routes as add_stage3_routes
from .zotero_api import ZOTERO, add_routes as add_zotero_routes  # noqa: E402
from .task_runner import TaskRunner, add_routes as add_task_routes
from .themes import (
    ThemeError,
    ThemeRegistry,
    render_boot_style,
    system_prefers_dark,
    themes_root,
)

UI_SETTING_KEYS = (
    "ui_theme",
    "ui_terminal_dock",
    "codebuddy_cli_path",
    "codebuddy_config_dir",
    "campus_lit_dir",
    "campus_chrome_port",
    "ui_stage3_notifications",
    "ui_language",
    # V3.1 Wave 10：外观工作台（对比度 / 字体 / 字号 / 三色覆盖）。
    "ui_contrast",
    "ui_font_family",
    "ui_font_size",
    "ui_theme_overrides",
    # V4.0 Wave 26：动效与微交互音效。前端只把它们当装饰层；后端只负责持久化。
    "ui_sound_enabled",
    "ui_sound_volume",
    "ui_motion",
    # V3.1 Wave 8：GROBID 外挂的地址、启动脚本与自动启动开关。
    "grobid_base",
    "grobid_launch_cmd",
    "grobid_auto_start",
    # V3.3 Wave 17：Zotero 的两个手动覆盖（空 = 自动探测；只读，永不写 Zotero）。
    "zotero_exe_path",
    "zotero_data_dir",
    # V4.0 Wave 37A：知网 CDP 的礼貌间隔（秒）。两个键一起验：单看合法、互相矛盾
    # （5 / 3）的配置会让 random.uniform 在批次跑到一半时抛错。
    "cnki_delay_min",
    "cnki_delay_max",
    # V4.3 Wave 39A：内置双层下载加速（跨主机并发 / 单文件分片 / 分片最小体积）。
    "download_concurrency",
    "download_segments",
    "download_segment_min_mb",
    # V4.3 Wave 39A：外部下载器总开关、默认条目、委托体积下限。``downloaders``
    # 本体也在这里——但**写入口只有一个**：``/api/downloaders`` 系列与这里都走
    # ``PortableConfig.validate()`` 的同一条规范化，所以不存在两套校验。
    "external_downloader_enabled",
    "default_downloader_id",
    "external_downloader_min_mb",
    "downloaders",
    # V4.3.1 Wave 42A：界面布局与终端尺寸。桌面端随机端口让 Origin 每次都变，
    # localStorage 因此保不住；这两份状态只能跟着 settings.json 走。
    "ui_page_layouts",
    "ui_terminal_sizes",
)

#: 设置接口里唯一"非持久化键"：``temp_max_mb`` 是 ``temp_max_bytes`` 的整数 MiB 视图。
TEMP_MAX_MB_KEY = "temp_max_mb"

GUARD = web.AppKey("guard", AccessGuard)
PORTABLE_ROOT = web.AppKey("portable_root", Path)
WEB_DIR = web.AppKey("web_dir", object)
THEMES = web.AppKey("themes", ThemeRegistry)
TERMINALS = web.AppKey("terminals", TerminalManager)
#: ``{"status": "pending"|"ok"|"error", "detail": ""}`` — filled by the cold-start
#: integrity probe thread, never by a request handler.
DB_INTEGRITY = web.AppKey("db_integrity", dict)
DB_INTEGRITY_THREAD = web.AppKey("db_integrity_thread", object)
#: Wave 11: the effective config, so the window shell can paint the real
#: background colour before WebView2 has parsed a byte of HTML.
CONFIG = web.AppKey("config", object)
#: Resolved once at startup: the OS light/dark preference the SSR style follows.
PREFERS_DARK = web.AppKey("prefers_dark", object)
# V3.0 Wave 4：环境自检的两个可注入探针（离线测试必须完全确定）。
GROBID_PROBE = web.AppKey("grobid_probe", object)
WHICH_FN = web.AppKey("which_fn", object)
# V3.1 Wave 8：GROBID 的状态机与"静默拉起"。starter 可注入，测试里不真起进程。
GROBID_MANAGER = web.AppKey("grobid_manager", object)
GROBID_STARTER = web.AppKey("grobid_starter", object)
#: Set in ``create_app``; one place that pushes a freshly saved config into the
#: live managers, so the agent API cannot forget the terminal or the pipeline.
SYNC_CONFIG = web.AppKey("sync_config", object)
#: Wave 20: ``Callable[[str | None], str | None]`` — the native folder chooser.
#: Injected here so a test never opens a real dialog (and never blocks on one).
FOLDER_PICKER = web.AppKey("folder_picker", object)

#: 帮助页展示的教程锚点。自检结果里的 ``anchor`` 一律取自这张表，前端只需滚动。
GROBID_ANCHOR = "grobid-setup"
CODEBUDDY_ANCHOR = "codebuddy-setup"
SOURCES_ANCHOR = "sources-guide"
ZOTERO_ANCHOR = "zotero-setup"
CAMPUS_CLI_BIN = ("codebuddy.ps1", "codebuddy.cmd", "codebuddy")
CAMPUS_SKILL_HINT = ("start-campus-chrome.ps1",
                     ".codebuddy/skills/campus-literature-download/SKILL.md",
                     # Wave 14: the same skill is projected to every agent engine,
                     # so a workspace synced only by Codex/Claude is ready too.
                     ".claude/skills/campus-literature-download/SKILL.md",
                     ".agents/skills/campus-literature-download/SKILL.md")

#: aiohttp 默认只收 1 MiB 的请求体（``client_max_size``），而"把一张合并表交给
#: Stage-2"曾经正是靠一个请求体传全量记录：1600 条约 2 MiB，直接撞成 413。
#: V4.0 Wave 33A 把主通道换成 ``session_id`` + ``selection``（请求体 < 1 KiB），
#: 这条 64 MiB 只是给尚未升级的调用方（CLI 脚本、外部集成、旧前端）留的兜底，
#: 不是鼓励用它传大数据。真正的上限该由业务校验表达，而不是一个 HTTP 层错误。
MAX_REQUEST_BODY_BYTES = 64 * 1024 * 1024  # 64 MiB safety net for legacy callers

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


#: How long a shutdown waits for the cold-start integrity probe. The probe is a
#: read-only ``PRAGMA quick_check``; on a 100 MB database that is ~3 s, and the
#: window is already closing, so waiting is the polite thing to do.
INTEGRITY_JOIN_SECONDS = 30.0

_HTML_TAG = re.compile(r"<html\b([^>]*)>", re.I)
_HEAD_CLOSE = re.compile(r"</head\s*>", re.I)
_HTML_THEME_ATTRS = re.compile(r"\s+data-(?:theme|contrast|theme-id)=\"[^\"]*\"", re.I)
_BOOT_STYLE = re.compile(r"<style\s+id=\"lm-boot-theme\">.*?</style>\s*", re.I | re.S)


def _scrub_root(text: str, root: Path) -> str:
    """Never let a SQLite error message carry the user's absolute path out."""
    try:
        return str(text).replace(str(root), "<portable>")
    except Exception:  # noqa: BLE001 - a scrubber must never raise
        return str(text)


def probe_db_integrity(root: Path, state: dict) -> None:
    """Read-only ``PRAGMA quick_check`` on a throwaway connection.

    Runs on a daemon thread at startup: the GUI opens ``Database`` once per
    request with ``verify=False``, so this is the only place the expensive check
    happens. It never takes ``.litman.lock`` — ``mode=ro`` cannot corrupt
    anything and must work while a batch owns the write lock.
    """
    path = Path(root) / "data" / DB_FILENAME
    conn = None
    try:
        if not path.is_file():
            state.update({"status": "ok", "detail": "no database yet"})
            return
        conn = sqlite3.connect("file:%s?mode=ro" % path.as_posix(), uri=True,
                               timeout=2.0, check_same_thread=False)
        row = conn.execute("PRAGMA quick_check").fetchone()
        ok = row is not None and str(row[0]) == "ok"
        state.update({"status": "ok" if ok else "error",
                      "detail": "" if ok else _scrub_root(row[0] if row else "", root)})
    except sqlite3.Error as exc:
        state.update({"status": "error", "detail": _scrub_root(exc, root)})
    except OSError as exc:
        state.update({"status": "error", "detail": _scrub_root(exc, root)})
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _start_integrity_probe(app: web.Application, root: Path) -> None:
    state = {"status": "pending", "detail": ""}
    app[DB_INTEGRITY] = state
    thread = threading.Thread(target=probe_db_integrity, args=(root, state),
                              name="litman-db-integrity", daemon=True)
    app[DB_INTEGRITY_THREAD] = thread
    thread.start()


def inject_boot_theme(html: str, css: str, base: str, contrast: str) -> str:
    """Put the SSR theme into ``index.html``: ``data-*`` on ``<html>`` + one style.

    Deliberately attribute-and-stylesheet only. The token still arrives through a
    ``<meta>`` tag (``auth.inject_token``), so ``script-src 'self'`` stays byte
    for byte what ADR-0002 shipped.
    """
    base = "dark" if str(base).casefold() == "dark" else "light"
    contrast = "high" if str(contrast).casefold() == "high" else "default"
    html = _BOOT_STYLE.sub("", html)  # idempotent: re-injecting replaces, never stacks
    match = _HTML_TAG.search(html)
    if match:
        attrs = _HTML_THEME_ATTRS.sub("", match.group(1))
        html = (html[:match.start()]
                + '<html%s data-theme="%s" data-contrast="%s">' % (attrs, base, contrast)
                + html[match.end():])
    block = '<style id="lm-boot-theme">\n%s</style>\n' % css
    close = _HEAD_CLOSE.search(html)
    if close:
        return html[:close.start()] + block + html[close.start():]
    return html + block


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
               env_refresher=None,
               grobid_probe=None,
               which_fn=None,
               grobid_starter=None,
               zotero_service=None,
               folder_picker=None,
               prefers_dark: bool | None = None,
               cnki_cdp_factory=None,
               cnki_sleep_fn=None) -> web.Application:
    """Build the application. The caller binds it (see :func:`start_server`).

    ``pipeline_manager`` / ``stage3_bridge`` exist so tests can inject a fake
    discovery, a fake executor and a fake Chrome launcher: the whole Stage-1/2/3
    surface stays offline and deterministic. ``opener`` does the same for the two
    "open with the OS" buttons — an offline test must never spawn a PDF reader.
    ``env_refresher`` replaces the Windows registry reader used by
    ``GET /api/sources?refresh_env=1``; it must be injected here rather than
    written onto a frozen ``web.Application``.

    ``grobid_probe`` / ``which_fn`` exist for ``GET /api/diagnostics``: an
    offline test must be able to answer "is GROBID alive" and "is there a
    codebuddy binary on PATH" without touching the network or the real PATH.
    ``grobid_starter`` does the same for ``POST /api/grobid/start``: tests get a
    fake process object instead of a real JVM.

    ``folder_picker`` is a ``Callable[[str | None], str | None]`` — Wave 20's
    native folder chooser. Left at ``None`` the platform default is used, which
    is a *real* dialog on Windows; every unit test injects a fake so the suite
    stays offline and never waits on a human.

    ``cnki_cdp_factory`` / ``cnki_sleep_fn`` (Wave 37A) are the same idea for the
    CNKI CDP engine: the factory is ``Callable[[int], CdpClient]`` and the sleep
    function replaces ``asyncio.sleep``. With both injected the whole
    capture/enrich/Stage-3 chain runs against a mock CDP endpoint in a test, in
    real time and in-process — no Chrome, no waiting.
    """
    root = Path(portable_root).expanduser().resolve()
    paths = init_portable_root(root)
    if config is None:
        try:
            config = load_config(paths)
        except PortableError:
            config = PortableConfig()

    guard = guard or AccessGuard()
    app = web.Application(
        middlewares=[make_middleware(guard)],
        client_max_size=MAX_REQUEST_BODY_BYTES,
    )
    app[GUARD] = guard
    app[PORTABLE_ROOT] = root
    app[WEB_DIR] = Path(web_dir).expanduser().resolve() if web_dir else None
    app[CONFIG] = config
    app[PREFERS_DARK] = system_prefers_dark() if prefers_dark is None else bool(prefers_dark)
    app[THEMES] = ThemeRegistry(root)
    app[GROBID_PROBE] = grobid_probe or _default_grobid_probe
    app[WHICH_FN] = which_fn or shutil.which
    app[GROBID_STARTER] = grobid_starter
    app[GROBID_MANAGER] = GrobidManager(root, starter=grobid_starter)
    app[FOLDER_PICKER] = folder_picker or default_folder_picker

    # V3.3 Wave 17: Zotero is a *neighbour*, so it is constructed lazily and its
    # real implementation is created here — an injected one (tests) wins.
    from ..integrations.zotero import ZoteroService
    zotero = zotero_service or ZoteroService(root, config)
    app[ZOTERO] = zotero

    terminals = terminal_manager or TerminalManager(root, config)
    app[TERMINALS] = terminals
    pipeline = pipeline_manager or PipelineManager(root, config=config)
    bridge = stage3_bridge or Stage3Bridge(root, terminal_manager=terminals)
    # V4.0 Wave 37A：知网 CDP 的两个后台管理器在多处被惰性创建（路由那边也会兜底），
    # 这里先把注入的两个钩子挂上去——它们只是属性，不建连接、不起任务。
    for holder in (pipeline, bridge):
        for name, value in (("cnki_cdp_factory", cnki_cdp_factory),
                            ("cnki_sleep_fn", cnki_sleep_fn)):
            if value is not None and not hasattr(holder, name):
                try:
                    setattr(holder, name, value)
                except AttributeError:  # pragma: no cover - 冻结的假对象
                    pass

    # The bridge watches terminal output for [LM_ATTENTION] markers; wiring it
    # here keeps the PTY layer free of any Stage-3 knowledge.
    observer = getattr(bridge, "observe_terminal_output", None)
    setter = getattr(terminals, "set_output_observer", None)
    if callable(observer) and callable(setter):
        setter(observer)

    r = app.router
    r.add_get("/api/health", _health)
    r.add_get("/api/diagnostics", _diagnostics)
    # V3.4 Wave 21: paste-ready MCP config for the settings page. Read-only: the
    # file itself is only ever written by the terminal manager (or the user).
    r.add_get("/api/mcp/config", _mcp_config)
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
    # V3.1 Wave 7: the agent engine registry. ``/api/agents/default`` is declared
    # before the DELETE route on purpose — aiohttp matches in registration order
    # and ``{agent_id}`` would otherwise swallow the literal "default" segment.
    r.add_get("/api/agents", _agents_list)
    r.add_post("/api/agents", _agents_upsert)
    r.add_post("/api/agents/default", _agents_default)
    r.add_delete("/api/agents/{agent_id}", _agents_delete)
    # V4.3 Wave 39A: the external downloader registry. ``/api/downloaders/default``
    # is declared before the parameterised routes for the same reason as agents.
    r.add_get("/api/downloaders", _downloaders_list)
    r.add_post("/api/downloaders", _downloaders_upsert)
    r.add_post("/api/downloaders/default", _downloaders_default)
    r.add_post("/api/downloaders/{downloader_id}/test", _downloaders_test)
    r.add_delete("/api/downloaders/{downloader_id}", _downloaders_delete)
    # V3.1 Wave 8: GROBID 的状态与静默启动。两者都会阻塞（探测 1.5s、起进程
    # 可能几百毫秒），所以handler 内部一律 to_thread。
    r.add_get("/api/grobid/status", _grobid_status)
    r.add_post("/api/grobid/start", _grobid_start)
    # V3.4 Wave 20: the native folder chooser behind 「选择文件夹…」. Declared with
    # the other system routes so it can never be shadowed by a catch-all.
    r.add_post("/api/system/pick-folder", _system_pick_folder)
    # Stage-1/2 (discover + live pipeline) and Stage-3 (browser bridge) routes.
    add_pipeline_routes(app, pipeline, guard)
    add_stage3_routes(app, bridge)
    # V3.3 Wave 17: the Zotero slice (status / launch / matches / export / push).
    add_zotero_routes(app, root, opener=opener)
    # Wave 12: the shared progress registry. Mounted after the library routes so
    # ``/api/tasks/active`` cannot be shadowed by ``/api/tasks/{task_id}``.
    add_task_routes(app, TaskRunner())

    def _sync_config(next_config: PortableConfig) -> None:
        """A settings save must reach the live managers, not just settings.json."""
        app[CONFIG] = next_config
        terminals.config = next_config
        pipeline.config = next_config
        # V4.0 Wave 37A：知网节流间隔是可在设置页改的，改完必须立刻生效。
        for holder in (pipeline, bridge):
            setter = getattr(getattr(holder, "cnki_enrich", None), "set_config", None)
            if callable(setter):
                setter(next_config)
            setter = getattr(getattr(holder, "cnki_stage3", None), "set_config", None)
            if callable(setter):
                setter(next_config)
        # A changed override must invalidate Zotero's cached detection immediately.
        if hasattr(app[ZOTERO], "set_config"):
            app[ZOTERO].set_config(next_config)

    app[SYNC_CONFIG] = _sync_config

    # Cold-start integrity probe: ``short_db`` opens with ``verify=False`` so the
    # first HTTP request never pays for a full ``quick_check`` (2.87 s on the
    # 100 MB library). The result lands in ``/api/health`` /
    # ``/api/diagnostics`` as pending → ok/error.
    _start_integrity_probe(app, root)

    # Stage-4 shell: library browsing / two-phase plans, review desk, sources.
    add_library_routes(app, root, opener=opener)
    add_review_source_routes(app, root, opener=opener, on_config=_sync_config,
                             env_refresher=env_refresher)
    r.add_get("/{tail:.*}", _static_or_index)

    async def _cleanup(_app: web.Application) -> None:
        _app[TERMINALS].close_all()
        thread = _app.get(DB_INTEGRITY_THREAD)
        if isinstance(thread, threading.Thread) and thread.is_alive():
            thread.join(INTEGRITY_JOIN_SECONDS)
        # V4.0 Wave 37A：知网 CDP 后台任务是本进程里唯一会长期持有 WebSocket 的
        # 东西。不清掉它，一次关窗就会在退出时留下一串 "Unclosed client session"
        # / "Unclosed connector" 的 ResourceWarning——而且要等 GC 才收。
        for holder in (_app[PIPELINE], _app.get(STAGE3)):
            for name in ("cnki_enrich", "cnki_stage3"):
                manager = getattr(holder, name, None)
                closer = getattr(manager, "aclose", None)
                if callable(closer):
                    try:
                        await closer()
                    except Exception:  # noqa: BLE001 - 关停阶段不追究
                        pass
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
        "db_integrity": dict(app[DB_INTEGRITY]),
        "active_theme": active["id"],
        "theme_base": active["base"],
        "backdrop": active["backdrop"],
        "host": guard.host,
        "python": "%d.%d.%d" % sys.version_info[:3],
    })


async def _mcp_config(request: web.Request) -> web.Response:
    """``GET /api/mcp/config`` — the paste-ready MCP block (V3.4 Wave 21).

    Read-only by design: it reports what ``.mcp.json`` says and what we *would*
    write, and never writes. A corrupt file is reported verbatim; the settings
    card can still show the correct entry for the user to paste elsewhere.
    """
    root: Path = request.app[PORTABLE_ROOT]
    payload = await asyncio.to_thread(_mcp_config_payload, root)
    return _json(payload)


def _mcp_config_payload(root: Path) -> dict:
    from ..mcp import (MCP_CONFIG_FILENAME, PROTOCOL_VERSIONS, SERVER_NAME,
                       build_mcp_server_entry, read_mcp_config, tool_summaries)

    entry = build_mcp_server_entry(root)
    current = read_mcp_config(root)
    servers: dict = {}
    config_text = ""
    merged_ok = False
    if current["ok"]:
        existing = current["payload"].get("mcpServers")
        if existing is None or isinstance(existing, dict):
            servers = dict(existing or {})
            servers[SERVER_NAME] = entry
            merged_ok = True
            config_text = json.dumps({"mcpServers": servers}, ensure_ascii=False,
                                     indent=2) + "\n"
    if not config_text:
        servers = {SERVER_NAME: entry}
        config_text = json.dumps({"mcpServers": servers}, ensure_ascii=False,
                                 indent=2) + "\n"
    tools = tool_summaries()
    return {
        "ok": True,
        "server_name": SERVER_NAME,
        "server": entry,
        "config_path": str(root / MCP_CONFIG_FILENAME),
        "config_relative": MCP_CONFIG_FILENAME,
        "config_exists": bool(current["exists"]),
        "config_ok": bool(current["ok"]),
        "config_error": current.get("error") or "",
        "config_detail": current.get("detail") or "",
        "merged_ok": merged_ok,
        "server_names": sorted(servers),
        "config_json": config_text,
        "mcpServers": servers,
        "tool_count": len(tools),
        "tools": tools,
        "protocol_versions": list(PROTOCOL_VERSIONS),
        "transport": "stdio (JSON-RPC 2.0, newline-delimited UTF-8)",
    }


def _mcp_summary(root: Path, terminals=None) -> dict:
    """A three-field probe for ``/api/diagnostics``: never writes, never probes."""
    from ..mcp import MCP_CONFIG_FILENAME

    path = root / MCP_CONFIG_FILENAME
    try:
        exists = path.is_file()
    except OSError:
        exists = False
    summary = {"ok": True, "transport": "stdio", "tool_count": _mcp_tool_count(),
               "config_exists": bool(exists), "config_path": str(path)}
    status = getattr(terminals, "mcp_sync_status", None)
    if isinstance(status, dict) and status:
        summary["last_sync"] = {"ok": bool(status.get("ok")),
                                "written": bool(status.get("written")),
                                "error": str(status.get("error") or "")}
    return summary


def _mcp_tool_count() -> int:
    try:
        from ..mcp.tools import TOOLS

        return len(TOOLS)
    except Exception:  # noqa: BLE001 - diagnostics is allowed to be approximate
        return 0


async def _diagnostics(request: web.Request) -> web.Response:
    """只读环境自检：帮助页「环境自检」卡片的唯一数据源。
    三条纪律：不联网（GROBID 只探回环）、不写库（短连接只读，锁按需释放）、
    **绝不回传任何环境变量的值**——只回传"有/没有"。同样绝不出现任何开发机
    个人路径：建议路径要么来自 ``shutil.which`` 的真实命中，要么是便携结构。
    """
    app = request.app
    root: Path = app[PORTABLE_ROOT]
    paths = init_portable_root(root)
    try:
        config = load_config(paths)
    except PortableError:
        config = PortableConfig()

    grobid = await asyncio.to_thread(_grobid_probe_for(app, config))
    if not isinstance(grobid, dict):
        grobid = {}
    cli = _path_probe(config.codebuddy_cli_path, kind="file")
    config_dir = _path_probe(config.codebuddy_config_dir, kind="dir")
    campus = _path_probe(config.campus_lit_dir, kind="dir")
    campus["ready"] = bool(campus["exists"]) and any(
        (Path(campus["path"]) / hint).exists() for hint in CAMPUS_SKILL_HINT)
    # Wave 14: a portable deployment ships its skills next to the EXEs, so the
    # campus skill can be ready with no ``campus_lit_dir`` at all. The repo
    # fallback is deliberately off here: a bare test root must stay unconfigured
    # even though the checkout it lives in has ``skills/``.
    bundled_in_root = list_bundled_skills(root, include_repo_fallback=False)
    bundled_ready = any(entry.get("name") == "campus-literature-download"
                        for entry in bundled_in_root)

    sources = _source_summary(paths, config)
    overview = await asyncio.to_thread(db_access.safe_overview, root)
    libraries = int(overview.get("libraries") or 0) if overview.get("ok") else 0
    # Order matters: ``_suggested_paths`` owns the first ``which`` probes on
    # purpose (it documents "ps1, then cmd, then bare"), so the agent registry —
    # which probes four more binaries — must run after it.
    suggested = _suggested_paths(root, app[WHICH_FN])
    engines = effective_agents(config, which_fn=app[WHICH_FN])

    return _json({
        "ok": True,
        "portable_root": str(root),
        "grobid": {
            "available": bool(grobid.get("available")),
            "base": str(grobid.get("base") or config.grobid_base),
            "optional": True,
            "anchor": GROBID_ANCHOR,
        },
        "codebuddy": {
            "cli": cli,
            "config_dir": config_dir,
            "campus_lit": campus,
            # Ready when the CLI exists *and* the campus skill is reachable —
            # either from the user's own campus_lit_dir or from the skill bundle
            # shipped inside the portable root (Wave 14 zero-config).
            "ready": bool(cli["exists"]) and (bool(campus["ready"]) or bool(bundled_ready)),
            "bundled_ready": bool(bundled_ready),
            "optional": True,
            "anchor": CODEBUDDY_ANCHOR,
            "chrome_port": int(config.campus_chrome_port),
        },
        # V3.3 Wave 17: Zotero is optional and strictly read-only here. Detection is
        # a loopback ping plus two small files; the library index (which copies
        # ``zotero.sqlite``) is deliberately NOT read on this endpoint.
        "zotero": await asyncio.to_thread(_zotero_summary, app, root),
        # V3.4 Wave 21: stdio MCP server availability (no file writes, no probe).
        "mcp": _mcp_summary(root, app.get(TERMINALS)),
        # Names only: a diagnostic payload must never turn into a file listing of
        # somebody's disk.
        "bundled_skills": [str(entry.get("name")) for entry in bundled_in_root],
        "sources": dict(sources, anchor=SOURCES_ANCHOR),
        "libraries_count": libraries,
        "db": {"ok": bool(overview.get("ok")), "error": str(overview.get("error") or ""),
               "integrity": dict(app[DB_INTEGRITY])},
        "suggested_paths": suggested,
        # V3.1 Wave 7: which engines the user could actually open right now.
        # Names and booleans only — never a command line, never an env value.
        "agents": {
            "default_agent_id": config.default_agent_id,
            "installed": [item["id"] for item in engines if item.get("installed")],
            "total": len(engines),
        },
    })


def _zotero_summary(app: web.Application, root: Path) -> dict:
    """Detection + ``baseAttachmentPath`` audit — no snapshot, no writes.

    A broken Zotero install (or a hostile registry) must never 500 the help page,
    so every failure collapses into ``installed: false`` with the code kept for
    diagnosis.
    """
    from ..integrations.zotero import ZOTERO_ANCHOR as ANCHOR, ZoteroError

    service = app.get(ZOTERO)
    if service is None:  # pragma: no cover - create_app always sets it
        return {"installed": False, "anchor": ZOTERO_ANCHOR}
    try:
        status = service.detect()
        roots = _library_roots(root)
        alignment = service.alignment(roots)
        payload = status.to_dict()
        payload["alignment"] = alignment
        payload["anchor"] = ANCHOR
        payload["library_roots"] = roots
        return payload
    except ZoteroError as exc:  # pragma: no cover - defensive
        return {"installed": False, "error": exc.code, "detail": exc.detail,
                "anchor": ANCHOR}
    except Exception:  # noqa: BLE001 - a probe must never break the page
        return {"installed": False, "error": "E_ZOTERO_PROBE", "anchor": ANCHOR}


def _library_roots(root: Path) -> list:
    """Registered library roots, read through a short read-only connection."""
    try:
        with db_access.short_readonly_db(root) as database:
            rows = database._conn.execute(
                "SELECT root_path FROM libraries ORDER BY id").fetchall()
        return [str(row[0]) for row in rows if str(row[0] or "").strip()]
    except Exception:  # noqa: BLE001 - diagnostics最近似答案即可
        return []


def _default_grobid_probe(base: str | None = None) -> dict:
    from litman.discovery.health import detect_grobid_status

    try:
        return detect_grobid_status(base) if base else detect_grobid_status()
    except Exception:  # noqa: BLE001 - a broken probe must not 500 the help page
        return {"available": False, "base": base or "", "detail": "", "optional": True}


def _grobid_probe_for(app: web.Application, config: PortableConfig):
    """把"探测"绑定到用户配置的地址，得到一个 0 参可调用对象。

    只有出厂探针会被重新绑定：测试注入的 ``grobid_probe=lambda: {...}`` 必须继续
    以原样（0 参）被调用，否则一整套离线用例会突然 TypeError。
    """
    probe = app[GROBID_PROBE]
    if probe is _default_grobid_probe:
        return lambda: _default_grobid_probe(config.grobid_base)
    return probe


def _path_probe(value, *, kind: str) -> dict:
    text = str(value or "").strip()
    if not text:
        return {"configured": False, "exists": False, "path": ""}
    path = Path(text).expanduser()
    exists = path.is_file() if kind == "file" else path.is_dir()
    return {"configured": True, "exists": bool(exists), "path": str(path)}


def _source_summary(paths, config: PortableConfig) -> dict:
    """只统计数量。源名与密钥名都不出现在这里——帮助页不需要它们。"""
    try:
        from litman.acquisition import source_registry

        entries = source_registry.list_sources(paths, config)
    except Exception:  # noqa: BLE001 - a broken plugin must not break diagnostics
        return {"total": 0, "enabled": 0, "effective": 0, "unpaywall_ready": False,
                "error": "E_SOURCES_UNAVAILABLE"}
    total = len(entries)
    enabled = sum(1 for entry in entries if entry.get("enabled"))
    effective = sum(1 for entry in entries if entry.get("effective_enabled"))
    unpaywall_ready = any(
        str(entry.get("name")) == "unpaywall" and entry.get("effective_enabled")
        for entry in entries)
    return {"total": total, "enabled": enabled, "effective": effective,
            "unpaywall_ready": bool(unpaywall_ready)}


def _suggested_paths(root: Path, which_fn) -> dict:
    """``which`` 命中就据安装根推导；未命中就给便携目录里的建议结构。"""
    for name in CAMPUS_CLI_BIN:
        try:
            hit = which_fn(name)
        except Exception:  # noqa: BLE001 - a broken PATH read is just a miss
            hit = None
        if not hit:
            continue
        cli = Path(str(hit)).expanduser()
        base = cli.parent.parent if cli.parent.name.casefold() == "bin" else cli.parent
        return {
            "codebuddy_cli_path": str(cli),
            "campus_lit_dir": str(base / "campus-lit"),
            "codebuddy_config_dir": str(base / "data"),
            "detected_from_system": True,
        }
    base = root / "tools" / "CodeBuddyCLI"
    return {
        "codebuddy_cli_path": str(base / "bin" / "codebuddy.ps1"),
        "campus_lit_dir": str(base / "campus-lit"),
        "codebuddy_config_dir": str(base / "data"),
        "detected_from_system": False,
    }


async def _overview(request: web.Request) -> web.Response:
    # Counting 15k works/files opens the DB and reads three tables: on the event
    # loop that stalled every other request behind it (Wave 6).
    payload = await asyncio.to_thread(db_access.safe_overview, request.app[PORTABLE_ROOT])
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
    # The boot style reads ``app[CONFIG]``; a theme change must not leave the
    # next page load painting yesterday's contrast/font/overrides.
    try:
        request.app[SYNC_CONFIG](load_config(init_portable_root(
            request.app[PORTABLE_ROOT])))
    except (PortableError, OSError):
        pass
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


def _ui_settings_view(config) -> dict:
    """设置接口的读视图：持久化键原样带上，``temp_max_mb`` 由字节数换算出来。

    ``temp_max_bytes`` 是磁盘上的真相（旧 ``settings.json`` 里就是它），界面要的是
    整数 MiB——两个名字都给，读的一方不用自己去除 1024*1024，写的一方也不会因为
    单位换算写回一个"看起来对但其实差 1 MiB"的字节数。
    """
    view = {key: getattr(config, key) for key in UI_SETTING_KEYS}
    view["temp_max_mb"] = temp_max_mb(config)
    return view


async def _settings_get(request: web.Request) -> web.Response:
    paths = init_portable_root(request.app[PORTABLE_ROOT])
    config = load_config(paths)
    return _json({"ok": True, "settings": _ui_settings_view(config)})


async def _settings_patch(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    if not isinstance(payload, dict) or not payload:
        return _json({"ok": False, "error": "E_BAD_JSON"}, 400)
    unknown = [key for key in payload
               if key not in UI_SETTING_KEYS and key != TEMP_MAX_MB_KEY]
    if unknown:
        return _json({"ok": False, "error": "E_UNKNOWN_FIELD",
                      "detail": ", ".join(sorted(unknown))}, 400)
    paths = init_portable_root(request.app[PORTABLE_ROOT])
    config = load_config(paths)
    # ``temp_max_mb`` 只活在请求/响应里，落盘的永远是字节数（``temp_max_bytes``）。
    payload = dict(payload)
    temp_mb = payload.pop(TEMP_MAX_MB_KEY, None)
    for key, value in payload.items():
        setattr(config, key, value)
    try:
        if temp_mb is not None:
            config.temp_max_bytes = normalize_temp_max_mb(temp_mb)
        config.validate()
        save_config(paths, config)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    request.app[TERMINALS].config = config
    request.app[PIPELINE].config = config
    registry: ThemeRegistry = request.app[THEMES]
    return _json({"ok": True, "settings": _ui_settings_view(config),
                  "active": registry.active()["id"]})


def _agents_state(request: web.Request) -> tuple:
    """``(paths, config)`` freshly read from disk — the config file is the truth."""
    paths = init_portable_root(request.app[PORTABLE_ROOT])
    return paths, load_config(paths)


def _guarded_config(app: web.Application) -> PortableConfig:
    """只读端点用：settings.json 坏了也要能回答"当前是什么状态"。"""
    paths = init_portable_root(app[PORTABLE_ROOT])
    try:
        return load_config(paths)
    except PortableError:
        return PortableConfig()


async def _grobid_status(request: web.Request) -> web.Response:
    app = request.app
    config = _guarded_config(app)
    manager: GrobidManager = app[GROBID_MANAGER]
    payload = await asyncio.to_thread(manager.status, config,
                                      _grobid_probe_for(app, config))
    return _json(dict(payload, ok=True))


async def _grobid_start(request: web.Request) -> web.Response:
    app = request.app
    config = _guarded_config(app)
    manager: GrobidManager = app[GROBID_MANAGER]
    try:
        payload = await asyncio.to_thread(manager.start, config,
                                          _grobid_probe_for(app, config))
    except GrobidStartError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    return _json(payload)


async def _system_pick_folder(request: web.Request) -> web.Response:
    """``POST /api/system/pick-folder`` — the native chooser, off the event loop.

    The dialog is modal and a human may stare at it for minutes, so the handler
    never awaits it: the injected callable is handed to a worker thread. A closed
    dialog is a *successful* answer (``cancelled: true``); an environment with no
    GUI chooser at all is not, and says so with a stable code the UI can explain
    rather than dumping a Tcl traceback into a toast.
    """
    payload = await _read_json(request)
    initial = str(payload.get("initial_dir") or "").strip() or None
    picker = request.app.get(FOLDER_PICKER)
    if not callable(picker):
        return _json({"ok": False, "error": "E_FOLDER_PICKER_UNAVAILABLE",
                      "detail": "no native folder chooser is wired into this process"}, 501)
    try:
        picked = await asyncio.to_thread(picker, initial)
    except FolderPickerUnavailable as exc:
        return _json({"ok": False, "error": "E_FOLDER_PICKER_UNAVAILABLE",
                      "detail": str(exc)[:400]}, 501)
    except Exception as exc:  # noqa: BLE001 - a broken picker is a 500, not a crash
        return _json({"ok": False, "error": "E_FOLDER_PICKER_FAILED",
                      "detail": type(exc).__name__}, 500)
    text = str(picked or "").strip()
    if not text:
        return _json({"ok": True, "cancelled": True, "path": ""})
    return _json({"ok": True, "cancelled": False, "path": text,
                  "suggested_name": suggested_library_name(text)})


def _agents_view(config: PortableConfig, request: web.Request) -> dict:
    return {
        "ok": True,
        "default_agent_id": config.default_agent_id,
        "agents": effective_agents(config, which_fn=request.app[WHICH_FN]),
        "presets": [{"id": preset["id"], "name": preset["name"],
                     "env_hint": preset["default_env_hint"]}
                    for preset in BUILTIN_AGENT_PRESETS],
        "legacy": {"codebuddy_cli_path": config.codebuddy_cli_path,
                   "codebuddy_config_dir": config.codebuddy_config_dir},
    }


async def _agents_list(request: web.Request) -> web.Response:
    _, config = _agents_state(request)
    return _json(_agents_view(config, request))


async def _agents_upsert(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    raw = payload.get("agent") if isinstance(payload.get("agent"), dict) else payload
    try:
        entry = normalize_agent_entry(raw)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

    paths, config = _agents_state(request)
    # Order: built-in ids in registry order, then known customs in their old
    # order, then anything brand new. Re-saving an agent never reshuffles the UI.
    previous = [item.get("id") for item in config.agents]
    merged = {item.get("id"): dict(item) for item in config.agents}
    merged[entry["id"]] = entry
    ordered: list = []
    for preset in BUILTIN_AGENT_PRESETS:
        if preset["id"] in merged:
            ordered.append(merged.pop(preset["id"]))
    for agent_id in previous:
        if agent_id in merged:
            ordered.append(merged.pop(agent_id))
    ordered.extend(merged.values())
    config.agents = ordered
    if entry["id"] == "codebuddy":
        # Legacy mirrors: diagnostics and the CLI read these two fields.
        if entry["command"]:
            config.codebuddy_cli_path = entry["command"]
        config_dir = entry["env"].get("CODEBUDDY_CONFIG_DIR")
        if config_dir:
            config.codebuddy_config_dir = config_dir
    if payload.get("make_default") is True:
        config.default_agent_id = entry["id"]
    try:
        config.validate()
        save_config(paths, config)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    request.app[SYNC_CONFIG](config)
    return _json(_agents_view(config, request), 201)


async def _agents_delete(request: web.Request) -> web.Response:
    agent_id = str(request.match_info["agent_id"] or "").strip().casefold()
    paths, config = _agents_state(request)
    remaining = [dict(item) for item in config.agents if item.get("id") != agent_id]
    if len(remaining) == len(config.agents):
        # Deleting a built-in that was never overridden changes nothing.
        return _json({"ok": True, "removed": False,
                      "detail": "no custom override for %s" % agent_id,
                      "agents": effective_agents(config, which_fn=request.app[WHICH_FN]),
                      "default_agent_id": config.default_agent_id})
    config.agents = remaining
    if config.default_agent_id == agent_id:
        config.default_agent_id = "codebuddy"
    try:
        config.validate()
        save_config(paths, config)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    request.app[SYNC_CONFIG](config)
    return _json({"ok": True, "removed": True,
                  "agents": effective_agents(config, which_fn=request.app[WHICH_FN]),
                  "default_agent_id": config.default_agent_id})


async def _agents_default(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    agent_id = str(payload.get("id") or "").strip().casefold()
    paths, config = _agents_state(request)
    known = {item["id"]: item for item in effective_agents(
        config, which_fn=request.app[WHICH_FN])}
    if agent_id not in known:
        return _json({"ok": False, "error": "E_AGENT_UNKNOWN", "detail": agent_id}, 404)
    if not known[agent_id].get("enabled", True):
        return _json({"ok": False, "error": "E_AGENT_DISABLED", "detail": agent_id}, 400)
    config.default_agent_id = agent_id
    try:
        config.validate()
        save_config(paths, config)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    request.app[SYNC_CONFIG](config)
    return _json(_agents_view(config, request))


def _downloaders_view(config: PortableConfig, request: web.Request) -> dict:
    """``GET /api/downloaders`` 的读视图：注册表 + 每个条目的本机探测状态。"""
    return {
        "ok": True,
        "enabled": bool(config.external_downloader_enabled),
        "default_id": config.default_downloader_id,
        "min_mb": config.external_downloader_min_mb,
        "downloaders": effective_downloaders(config),
    }


async def _downloaders_list(request: web.Request) -> web.Response:
    _, config = _agents_state(request)
    return _json(_downloaders_view(config, request))


async def _downloaders_upsert(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    raw = payload.get("downloader") if isinstance(payload.get("downloader"), dict) else payload
    try:
        entry = normalize_downloader_entry(raw)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

    paths, config = _agents_state(request)
    previous = [item.get("id") for item in config.downloaders]
    merged = {item.get("id"): dict(item) for item in config.downloaders}
    merged[entry["id"]] = entry
    ordered: list = []
    for preset in BUILTIN_DOWNLOADER_PRESETS:
        if preset["id"] in merged:
            ordered.append(merged.pop(preset["id"]))
    for downloader_id in previous:
        if downloader_id in merged:
            ordered.append(merged.pop(downloader_id))
    ordered.extend(merged.values())
    config.downloaders = ordered
    if payload.get("make_default") is True:
        config.default_downloader_id = entry["id"]
    try:
        config.validate()
        save_config(paths, config)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    request.app[SYNC_CONFIG](config)
    return _json(_downloaders_view(config, request), 201)


async def _downloaders_delete(request: web.Request) -> web.Response:
    downloader_id = str(request.match_info["downloader_id"] or "").strip().casefold()
    paths, config = _agents_state(request)
    if any(preset["id"] == downloader_id for preset in BUILTIN_DOWNLOADER_PRESETS):
        # 内置预设"删不掉"：删掉它只会让它退回出厂值，列表里还剩一份。这个 409 是
        # 诚实的回答——想停用它就改 enabled，想恢复默认就 PATCH 空值。
        return _json({"ok": False, "error": "E_DOWNLOADER_BUILTIN",
                      "detail": "%s is a built-in preset and cannot be removed"
                                % downloader_id}, 409)
    remaining = [dict(item) for item in config.downloaders if item.get("id") != downloader_id]
    if len(remaining) == len(config.downloaders):
        return _json({"ok": False, "error": "E_DOWNLOADER_UNKNOWN",
                      "detail": downloader_id}, 404)
    config.downloaders = remaining
    if config.default_downloader_id == downloader_id:
        config.default_downloader_id = "motrix"
    try:
        config.validate()
        save_config(paths, config)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    request.app[SYNC_CONFIG](config)
    return _json({"ok": True, "removed": True,
                  **_downloaders_view(config, request)})


async def _downloaders_default(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    downloader_id = str(payload.get("id") or "").strip().casefold()
    paths, config = _agents_state(request)
    known = {item["id"]: item for item in effective_downloaders(config)}
    if downloader_id not in known:
        return _json({"ok": False, "error": "E_DOWNLOADER_UNKNOWN",
                      "detail": downloader_id}, 404)
    if not known[downloader_id].get("enabled", True):
        return _json({"ok": False, "error": "E_DOWNLOADER_DISABLED",
                      "detail": downloader_id}, 400)
    config.default_downloader_id = downloader_id
    try:
        config.validate()
        save_config(paths, config)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    request.app[SYNC_CONFIG](config)
    return _json(_downloaders_view(config, request))


async def _downloaders_test(request: web.Request) -> web.Response:
    """``POST /api/downloaders/{id}/test``：只探测连通性，绝不发真实下载任务。

    ``aria2_rpc`` 打一次 ``aria2.getVersion``；``cli`` 只查可执行文件是否存在
    ——IDM 这类程序一旦被真的启动就会在用户屏幕上弹框，那不该是"测一下"的后果。
    """
    downloader_id = str(request.match_info["downloader_id"] or "").strip().casefold()
    _, config = _agents_state(request)
    entry = next((item for item in effective_downloaders(config)
                  if item["id"] == downloader_id), None)
    if entry is None:
        return _json({"ok": False, "error": "E_DOWNLOADER_UNKNOWN",
                      "detail": downloader_id}, 404)
    from litman.acquisition.external_downloaders import test_downloader

    # 探测会等一个 HTTP 往返（最长 5s），必须在工作线程里做。
    report = await asyncio.to_thread(test_downloader, entry)
    return _json(dict(report, id=downloader_id), 200 if report.get("ok") else 400)


async def _terminal_list(request: web.Request) -> web.Response:
    manager: TerminalManager = request.app[TERMINALS]
    return _json({"ok": True, "sessions": manager.list_sessions(),
                  "presets": ["powershell"] + [item["id"] for item in manager.agents()
                                               if item.get("enabled", True)],
                  "default_agent_id": getattr(manager.config, "default_agent_id", "codebuddy")})


async def _terminal_create(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    manager: TerminalManager = request.app[TERMINALS]
    # V3.1 Wave 7: an explicit preset wins; otherwise the user's default engine.
    preset = str(payload.get("preset") or "").strip().casefold()
    if not preset:
        preset = str(getattr(manager.config, "default_agent_id", "") or "codebuddy")
    try:
        session = manager.create_session(
            preset=preset,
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
    themes: ThemeRegistry = request.app[THEMES]
    css, base, contrast, _bg = render_boot_style(
        themes.active(), request.app[CONFIG], prefers_dark=request.app[PREFERS_DARK])
    html = inject_boot_theme(html, css, base, contrast)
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
                       opener=None, env_refresher=None,
                       folder_picker=None,
                       prefers_dark: bool | None = None,
                       cnki_cdp_factory=None,
                       cnki_sleep_fn=None) -> ServerHandle:
    """Bind ``127.0.0.1:<port>`` (``port=0`` → random free port) and return a handle."""
    guard = AccessGuard(token)
    app = create_app(portable_root, web_dir, guard=guard, config=config,
                     terminal_manager=terminal_manager,
                     pipeline_manager=pipeline_manager, stage3_bridge=stage3_bridge,
                     opener=opener, env_refresher=env_refresher,
                     folder_picker=folder_picker,
                     prefers_dark=prefers_dark,
                     cnki_cdp_factory=cnki_cdp_factory,
                     cnki_sleep_fn=cnki_sleep_fn)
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
