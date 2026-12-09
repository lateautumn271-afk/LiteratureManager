"""V3.1 Wave 11：历史模块大清退、便携包瘦身、零闪烁首帧、SQLite v3。

四部分各守一条底线：

1. **切除即切除**：``tui`` / ``store`` / ``indexer`` 三个包在磁盘与 CLI 里都
   不存在了，``pyproject`` 不再声明 ``textual``；留下来的模块必须还能导入。
2. **双 EXE 按功能命名**：``LiteratureManager.exe`` 无控制台开窗，
   ``litman-cli.exe`` 有控制台跑 CLI；打包清单不再引用已删文件，排除清单
   精确到 19 个包，``pymupdf`` 必须留下。
3. **首帧零闪烁**：SSR 把 ``:root`` 令牌与 ``<html data-theme>`` 写进 HTML，
   纯 CSS、不新增任何内联 ``<script>``（``script-src 'self'`` 不许松动）；
   窗口背景色取真实主题色；``xterm`` 变成懒加载 chunk。
4. **SQLite v3**：``user_version=3``、``works_fts`` 由触发器实时同步、
   ``mtime_ns`` 对旧库做 ALTER、迁移前备份且只备份一次、冷启巡检不阻塞首条
   请求、FTS 查询可回退 LIKE。

全程离线：没有网络、没有真实用户目录、不重新打包。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import litman.portable as portable_module  # noqa: E402
from litman import cli  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.db import database as database_module  # noqa: E402
from litman.db.database import DB_FILENAME  # noqa: E402
from litman.portable import (  # noqa: E402
    PortableConfig,
    PortableError,
    clear_portable_cache,
    init_portable_root,
)
from litman.server import library_api  # noqa: E402
from litman.server import themes as themes_module  # noqa: E402
from litman.server.app import create_app, inject_boot_theme  # noqa: E402
from litman.server.themes import (  # noqa: E402
    BUILTIN_THEMES,
    ThemeError,
    render_boot_style,
    resolve_effective_theme,
)

BUILTIN = {theme["id"]: theme for theme in BUILTIN_THEMES}


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:  # pragma: no cover - defensive
        sys.modules.pop(name, None)
        raise
    return module


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. 历史死模块彻底切除
# --------------------------------------------------------------------------- #
class LegacyModulesAreGone(unittest.TestCase):
    def test_packages_no_longer_importable(self):
        for name in ("litman.tui", "litman.store", "litman.indexer"):
            with self.subTest(module=name):
                self.assertIsNone(importlib.util.find_spec(name),
                                  "%s 必须已从源码树删除" % name)
                self.assertFalse((SRC / name.replace(".", "/")).exists())

    def test_cli_keeps_every_active_command_and_drops_dead_ones(self):
        parser = cli.build_parser()
        choices = set(parser._subparsers._group_actions[0].choices)  # noqa: SLF001
        for dead in ("tui", "scan"):
            self.assertNotIn(dead, choices, "%s 子命令必须删除" % dead)
        for alive in ("init", "status", "intake", "library", "adopt", "db", "validate",
                      "plan", "approve", "apply", "manual-import", "reconcile",
                      "migrate-legacy", "export", "where", "discover", "pipeline",
                      "sources", "ui"):
            self.assertIn(alive, choices, "活跃产品命令 %s 不能被误删" % alive)

    def test_intake_survived_and_still_parses(self):
        self.assertIsNotNone(importlib.util.find_spec("litman.intake"))
        from litman.intake import batch  # noqa: PLC0415

        source = batch.Source.pasted("10.7717/peerj.4375\n")
        self.assertEqual((source.name, source.format), ("paste.txt", "paste"))
        self.assertEqual(source.data, b"10.7717/peerj.4375\n")
        self.assertEqual(batch.Source("a.txt", "txt", b"x").format, "txt")

    def test_pyproject_no_longer_declares_textual(self):
        text = _read(REPO / "pyproject.toml")
        self.assertNotIn("textual", text)
        self.assertIn('"litman" = ["db/*.sql"]', text)
        self.assertNotIn("store/*.sql", text)
        self.assertNotIn("*.tcss", text)

    def test_runtime_log_still_works_without_the_tui(self):
        from litman.runtime_log import redact  # noqa: PLC0415

        self.assertEqual(redact("api_key=abcdef"), "api_key=***")

    def test_tui_flag_is_gone_from_the_entry_point(self):
        entry = _load_module("lm_w11_main", REPO / "main.py")
        with mock.patch("litman.cli.main", side_effect=SystemExit(2)) as cli_main:
            with self.assertRaises(SystemExit):
                entry.main(["--tui"])
        cli_main.assert_called_once_with(["--tui"])

    def test_entry_point_opens_the_window_with_no_arguments(self):
        entry = _load_module("lm_w11_main2", REPO / "main.py")
        with mock.patch("litman.gui.launcher.run", return_value=0) as run, \
                mock.patch("litman.portable.default_portable_root",
                           return_value=Path("D:/Portable")):
            self.assertEqual(entry.main([]), 0)
        run.assert_called_once_with(str(Path("D:/Portable")))


# --------------------------------------------------------------------------- #
# 2. 便携包：双 EXE 命名 + 死依赖排除 + 清单不再指向已删文件
# --------------------------------------------------------------------------- #
class PackagingContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = _load_module("lm_w11_build",
                                REPO / "tools" / "build_portable_exe.py")

    def test_names_are_functional(self):
        self.assertEqual(self.tool.APP_NAME, "LiteratureManager")
        self.assertEqual(self.tool.CLI_NAME, "litman-cli")

    def test_gui_entry_is_windowed_and_cli_entry_is_console(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.tool.write_spec(Path(tmp) / "LiteratureManager.spec")
            text = spec.read_text(encoding="utf-8")
        gui_at = text.index("gui_analysis = Analysis(")
        cli_at = text.index("cli_analysis = Analysis(")
        gui_block, cli_block = text[gui_at:cli_at], text[cli_at:]
        self.assertIn('os.path.join(ROOT, "ui_main.py")', gui_block)
        self.assertIn('name=' + repr(self.tool.APP_NAME), gui_block)
        self.assertIn("console=False", gui_block)
        self.assertIn('os.path.join(ROOT, "main.py")', cli_block)
        self.assertIn('name=' + repr(self.tool.CLI_NAME), cli_block)
        self.assertIn("console=True", cli_block)

    def test_excludes_cover_the_dead_stack_but_never_pymupdf(self):
        excluded = set(self.tool.EXCLUDES)
        self.assertTrue({"scipy", "numpy", "pandas", "PIL", "sqlalchemy", "textual",
                         "pygments", "markdown_it", "uc_micro", "tree_sitter"} <= excluded)
        self.assertNotIn("pymupdf", excluded)
        self.assertNotIn("textual", set(self.tool.HIDDEN_IMPORTS))
        self.assertEqual(len(excluded), 20)

    def test_data_list_matches_files_that_exist(self):
        names = {source.name for source, _dest in self.tool.DATA}
        # Wave 14 把随包技能目录（``skills``）也纳入包数据，便携版才能零配置
        # 被多个 agent 发现；这里的契约是"列表里的每一项都真实存在"。
        self.assertEqual(names, {"schema_v1.sql", "_vendor", "skills"})
        for source, _dest in self.tool.DATA:
            self.assertTrue(source.exists(), source)

    def test_verify_tool_targets_the_cli_binary(self):
        tool = _load_module("lm_w11_verify",
                            REPO / "tools" / "verify_exe_vs_source_a29.py")
        self.assertEqual(tool.CLI_EXE.name, "litman-cli.exe")
        self.assertEqual(tool.GUI_EXE.name, "LiteratureManager.exe")
        self.assertIs(tool.EXE, tool.CLI_EXE)

    def test_benchmark_measures_the_live_walker(self):
        tool = _load_module("lm_w11_bench", REPO / "tools" / "benchmark_scan_a30.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "lib"
            (root / "a").mkdir(parents=True)
            (root / "a" / "one.pdf").write_bytes(b"%PDF-1.4\n")
            rows = tool.run_once(root)
        self.assertEqual(rows["rows"], 1)
        self.assertIsNone(rows["error"])


# --------------------------------------------------------------------------- #
# 3. 首帧主题（SSR）+ 窗口背景色 + xterm 懒加载
# --------------------------------------------------------------------------- #
class BootThemeResolution(unittest.TestCase):
    def test_dark_builtin_keeps_its_own_background(self):
        css, base, contrast, bg = render_boot_style(BUILTIN["dracula"], PortableConfig(),
                                                   prefers_dark=True)
        self.assertEqual((base, contrast, bg), ("dark", "default", "#282a36"))
        self.assertIn("--lm-bg: #282a36;", css)
        self.assertIn("background: #282a36;", css)

    def test_a_fixed_light_theme_ignores_the_os(self):
        """V4.0.1（Wave 28）：固定浅色主题不再跟随系统。

        旧断言 ``test_light_base_theme_follows_the_os`` 断言 ``win11-light`` 在
        ``prefers_dark=True`` 时解析成 ``dark``——这正是 v4.0.0 浅色模式背景被
        钉死在 Dracula 深色底的根因。Wave 28 要求只有 ``system_auto`` 为真的
        主题才允许跟系统走（前端 ``theme.ts`` 与后端 ``themes.py`` 同步），所以
        这条契约已过时，改为钉住新的不变量。跟随系统的行为由
        ``test_system_auto_theme_swaps_the_token_map`` 单独守住。
        """
        light = render_boot_style(BUILTIN["win11-light"], PortableConfig(),
                                  prefers_dark=False)
        dark = render_boot_style(BUILTIN["win11-light"], PortableConfig(),
                                 prefers_dark=True)
        self.assertFalse(BUILTIN["win11-light"].get("system_auto"))
        self.assertEqual(light[1], "light")
        self.assertEqual(dark[1], "light", "固定浅色主题必须无视系统深色偏好")
        # tokens 不变，解析出的 base 也不变
        self.assertIn("--lm-bg: #f3f3f3;", dark[0])

    def test_system_auto_theme_swaps_the_token_map(self):
        light, base_light, _c, _bg = render_boot_style(
            BUILTIN["win11-system"], PortableConfig(), prefers_dark=False)
        dark, base_dark, _c2, _bg2 = render_boot_style(
            BUILTIN["win11-system"], PortableConfig(), prefers_dark=True)
        self.assertIn("--lm-bg: #f3f3f3;", light)
        self.assertNotIn("--lm-bg: #f3f3f3;", dark)
        self.assertIn("--lm-bg: #202020;", dark)
        self.assertEqual((base_light, base_dark), ("light", "dark"))

    def test_three_colour_override_derives_the_whole_palette(self):
        config = PortableConfig(ui_theme_overrides={
            "--lm-bg": "#101418", "--lm-fg": "#f0f0f0", "--lm-accent": "#ff5500"})
        resolved = resolve_effective_theme(BUILTIN["win11-light"], config,
                                           prefers_dark=True)
        tokens = resolved["tokens"]
        self.assertEqual(resolved["base"], "dark", "深色背景必须把整体判成 dark")
        self.assertEqual(tokens["--lm-bg"], "#101418")
        self.assertEqual(tokens["--lm-bg-subtle"], themes_module.to_hex(
            themes_module._mix((16, 20, 24), themes_module._WHITE, 0.07)))
        self.assertEqual(tokens["--lm-terminal-fg"], "#f0f0f0")
        self.assertEqual(tokens["--lm-terminal-cursor"], "#ff5500")
        self.assertIn(tokens["--lm-accent-fg"], ("#ffffff", "#0b0d10"))

    def test_font_preferences_land_in_the_boot_style(self):
        config = PortableConfig(ui_font_family="mono", ui_font_size=16,
                                ui_contrast="high")
        css, _base, contrast, _bg = render_boot_style(BUILTIN["nord"], config,
                                                     prefers_dark=True)
        self.assertIn("--lm-font: \"Cascadia Mono\"", css)
        self.assertIn("--lm-font-size: 16px;", css)
        self.assertEqual(contrast, "high")

    def test_injection_is_dropped_not_escaped(self):
        hostile = {
            "id": "evil", "base": "dark", "backdrop": "solid",
            "tokens": {"--lm-bg": "#202020",
                       "--lm-fg": "#fff; } </style><script>alert(1)</script>",
                       "--lm-accent": "url(http://evil/x)"},
            "css": ".x { color: red }",
        }
        css, _base, _c, _bg = render_boot_style(hostile, PortableConfig(),
                                                prefers_dark=True)
        self.assertNotIn("<script", css)
        self.assertNotIn("</style", css)
        self.assertNotIn("url(http", css)
        self.assertIn("--lm-bg: #202020;", css)
        self.assertIn(".x { color: red }", css)

    def test_theme_css_with_html_escape_is_refused(self):
        with self.assertRaises(ThemeError):
            themes_module.validate_theme_css(".x{} /* </style><script> */")

    def test_boot_style_is_injected_into_the_document_head(self):
        html = ('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
                "</head><body><div id=\"root\"></div></body></html>")
        out = inject_boot_theme(html, ":root{--lm-bg:#282a36;}", "dark", "high")
        self.assertIn('<html lang="zh-CN" data-theme="dark" data-contrast="high">', out)
        self.assertLess(out.index('id="lm-boot-theme"'), out.index("</head>"))
        # idempotent: injecting twice must not duplicate the attributes or sheet
        again = inject_boot_theme(out, ":root{--lm-bg:#282a36;}", "dark", "high")
        self.assertEqual(again.count("data-theme="), 1)
        self.assertEqual(again.count('id="lm-boot-theme"'), 1)


class BootThemeOverHttp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text(
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '<style>html{background:#f3f3f3}</style></head><body>'
            '<div id="root"></div></body></html>', encoding="utf-8")

    async def _serve(self, *, prefers_dark: bool = True):
        """等价于 start_server()：先监听，再把真实端口交给 AccessGuard。"""
        app = create_app(self.root, self.web, prefers_dark=prefers_dark)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        # create_app() 只造 guard，不 bind；不 bind 时 host_ok() 恒为 False。
        app[_app_key("guard")].bind(client.server.port)
        return app, client

    async def test_index_carries_theme_without_any_inline_script(self):
        app, client = await self._serve()
        response = await client.get("/")
        self.assertEqual(response.status, 200)
        html = await response.text()
        csp = response.headers["Content-Security-Policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline' 'self", csp)
        self.assertIn('id="lm-boot-theme"', html)
        # win11-system is light-based but system_auto: a dark OS resolves dark.
        self.assertIn('data-theme="dark"', html)
        self.assertIn("--lm-bg: #202020;", html)
        self.assertEqual(html.count("<script"), 0, "SSR 不许新增内联脚本")
        self.assertIn('<meta name="litman-token"', html)

    async def test_health_exposes_the_integrity_probe(self):
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        deadline = time.time() + 15.0
        payload = {}
        while time.time() < deadline:
            response = await client.get("/api/health",
                                        headers={"X-Litman-Token": token})
            payload = await response.json()
            if payload["db_integrity"]["status"] != "pending":
                break
            await asyncio.sleep(0.05)
        self.assertEqual(payload["db_integrity"]["status"], "ok")
        self.assertEqual(payload["db_integrity"]["detail"], "no database yet")

    async def test_corrupt_database_is_reported_not_hidden(self):
        data = self.root / "data"
        data.mkdir(parents=True)
        init_portable_root(self.root)
        (data / DB_FILENAME).write_bytes(b"this is not a sqlite file" * 8)
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        deadline = time.time() + 15.0
        payload = {}
        while time.time() < deadline:
            response = await client.get("/api/diagnostics",
                                        headers={"X-Litman-Token": token})
            payload = await response.json()
            if payload["db"]["integrity"]["status"] != "pending":
                break
            await asyncio.sleep(0.05)
        self.assertEqual(payload["db"]["integrity"]["status"], "error")
        self.assertTrue(payload["db"]["integrity"]["detail"])


def _app_key(name: str):
    from litman.server import app as app_module  # noqa: PLC0415

    return getattr(app_module, name.upper())


class WindowShellBackground(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.launcher = _load_module("lm_w11_launcher",
                                    SRC / "litman" / "gui" / "launcher.py")

    def test_initial_theme_returns_the_real_background_colour(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "portable"
            paths = init_portable_root(root)
            config = portable_module.load_config(paths)
            config.ui_theme = "dracula"
            portable_module.save_config(paths, config)
            handle = mock.Mock()
            handle.app = create_app(root, None, prefers_dark=True)
            base, backdrop, bg = self.launcher._initial_theme(handle)
        self.assertEqual((base, backdrop, bg), ("dark", "mica", "#282a36"))

    def test_missing_registry_falls_back_to_something_dark(self):
        handle = mock.Mock()
        handle.app = {}
        with mock.patch.object(self.launcher, "_system_prefers_dark", return_value=True):
            base, _backdrop, bg = self.launcher._initial_theme(handle)
        self.assertEqual((base, bg), ("dark", "#202020"))


class FrontendFirstPaint(unittest.TestCase):
    def test_xterm_is_no_longer_on_the_critical_path(self):
        main = _read(REPO / "ui" / "src" / "main.tsx")
        dock = _read(REPO / "ui" / "src" / "components" / "TerminalDock.tsx")
        self.assertNotIn('import "@xterm/xterm/css/xterm.css"', main)
        self.assertIn("@xterm/xterm/css/xterm.css", dock)

    def test_dock_is_lazy_and_suspense_wrapped(self):
        text = _read(REPO / "ui" / "src" / "App.tsx")
        self.assertIn('lazy(loadTerminalDock)', text)
        self.assertIn('() => import("./components/TerminalDock")', text)
        self.assertIn("<Suspense fallback={null}>", text)
        self.assertIsNone(
            re.search(r"^import TerminalDock", text, re.M),
            "TerminalDock 不许再有同步 import")
        self.assertIn("waitForTerminalHandle", text)

    def test_boot_style_is_removed_after_apply(self):
        text = _read(REPO / "ui" / "src" / "theme.ts")
        self.assertIn('getElementById(BOOT_STYLE_ID)?.remove()', text)


# --------------------------------------------------------------------------- #
# 4. SQLite v3
# --------------------------------------------------------------------------- #
class PortableRootCache(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"
        clear_portable_cache()
        self.addCleanup(clear_portable_cache)

    def test_second_call_skips_every_write_probe(self):
        calls = []
        real = portable_module._writable

        def counting(directory):
            calls.append(directory.name)
            return real(directory)

        with mock.patch.object(portable_module, "_writable", counting):
            init_portable_root(self.root)
            self.assertEqual(len(calls), len(portable_module.SUBDIRS))
            init_portable_root(self.root)
            self.assertEqual(len(calls), len(portable_module.SUBDIRS),
                             "同一根第二次调用不允许再建临时文件")

    def test_missing_subdir_forces_a_reprobe(self):
        init_portable_root(self.root)
        (self.root / "cache").rmdir()
        calls = []
        real = portable_module._writable

        def counting(directory):
            calls.append(directory.name)
            return real(directory)

        with mock.patch.object(portable_module, "_writable", counting):
            init_portable_root(self.root)
        self.assertEqual(calls, ["cache"], "被删掉又重建的目录必须重新证明可写")

    def test_read_only_root_still_raises_and_the_cache_does_not_mask_it(self):
        init_portable_root(self.root)
        clear_portable_cache()
        with mock.patch.object(portable_module, "_writable", return_value=False):
            with self.assertRaises(PortableError) as caught:
                init_portable_root(self.root)
        self.assertEqual(caught.exception.code, "E_PORTABLE_NOT_WRITABLE")


class SchemaV3(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"

    def _seed(self, db):
        db.register_library("lib-a", "A", str(self.root / "lib"))
        alpha = db.upsert_work(doi="10.1/alpha", title="Deep Learning",
                               first_author_family="Zhang", year=2020,
                               bib={"authors": ["A Zhang"], "journal": "J Test"})
        beta = db.upsert_work(doi="10.1/beta", title="Protein Folding",
                              first_author_family="Curie", year=1999)
        alpha_file = db.upsert_file(library_id="lib-a", rel_path="A/alpha.pdf",
                                    size_bytes=4, sha256="a" * 64, mtime_ns=11)
        beta_file = db.upsert_file(library_id="lib-a", rel_path="B/beta.pdf",
                                   size_bytes=4, sha256="b" * 64, mtime_ns=22)
        db.link_work_file(alpha, alpha_file, "lib-a")
        db.link_work_file(beta, beta_file, "lib-a")
        return alpha, beta

    def test_fresh_store_is_v3_with_fts_and_mtime(self):
        db = Database(self.root)
        self.addCleanup(db.close)
        self.assertEqual(db._user_version(), database_module.SCHEMA_VERSION)
        # v3 是这一波引入的能力（mtime_ns + works_fts）；Wave 15 把版本抬到 4，
        # 所以这里只要求"至少 v3"，具体代数由 SCHEMA_VERSION 自己说了算。
        self.assertGreaterEqual(database_module.SCHEMA_VERSION, 3)
        self.assertTrue(db.fts_available)
        columns = {row[1] for row in db._conn.execute("PRAGMA table_info(files)")}
        self.assertIn("mtime_ns", columns)

    def test_triggers_keep_the_index_in_step_with_every_write(self):
        db = Database(self.root)
        self.addCleanup(db.close)
        alpha, beta = self._seed(db)
        self.assertEqual(self._match(db, '"alpha"*'), [alpha])
        self.assertEqual(self._match(db, '"beta.pdf"*'), [beta])

        db.upsert_work(doi="10.1/alpha", title="Shallow Thinking")
        self.assertEqual(self._match(db, '"learning"*'), [])
        self.assertEqual(self._match(db, '"shallow"*'), [alpha])

        db.move_file_record("lib-a", "A/alpha.pdf", "C/moved.pdf")
        self.assertEqual(self._match(db, '"alpha.pdf"*'), [])
        self.assertEqual(self._match(db, '"moved"*'), [alpha])

        db.delete_file_record("lib-a", "B/beta.pdf")
        self.assertEqual(self._match(db, '"beta.pdf"*'), [])

        db._conn.execute("DELETE FROM works WHERE id = ?", (alpha,))
        self.assertEqual(self._match(db, '"shallow"*'), [])

    def test_manual_sync_and_rebuild(self):
        db = Database(self.root)
        self.addCleanup(db.close)
        alpha, _beta = self._seed(db)
        db._conn.execute("DELETE FROM works_fts")  # simulate a hand-damaged index
        self.assertEqual(self._match(db, '"alpha"*'), [])
        self.assertTrue(db.sync_work_fts(alpha))
        self.assertEqual(self._match(db, '"alpha"*'), [alpha])
        self.assertEqual(db.rebuild_fts(), 2)

    def _match(self, db, query):
        return sorted(row[0] for row in db._conn.execute(
            "SELECT rowid FROM works_fts WHERE works_fts MATCH ?", (query,)))

    def test_v2_store_is_backed_up_migrated_and_backfilled_once(self):
        data = self.root / "data"
        data.mkdir(parents=True)
        path = data / DB_FILENAME
        conn = sqlite3.connect(str(path))
        conn.executescript(_V2_SCHEMA)
        conn.commit()
        conn.close()

        db = Database(self.root)
        self.assertEqual(db._user_version(), database_module.SCHEMA_VERSION)
        self.assertIn("mtime_ns", {row[1] for row in db._conn.execute(
            "PRAGMA table_info(files)")})
        self.assertEqual(self._match(db, '"legacy"*'), [1], "旧库必须回填 FTS")
        db.close()

        # 备份名跟着当前版本走（v3 时是 pre-v3-*，Wave 15 起是 pre-v4-*），
        # 断言"每个版本一次"而不是硬编码代数。
        backups = sorted((self.root / "backups").glob(
            "pre-v%d-*.sqlite3" % database_module.SCHEMA_VERSION))
        self.assertEqual(len(backups), 1, "迁移前必须留一份迁移前备份")
        self.assertGreater(backups[0].stat().st_size, 0)

        Database(self.root).close()
        self.assertEqual(len(list((self.root / "backups").glob(
            "pre-v%d-*.sqlite3" % database_module.SCHEMA_VERSION))), 1,
            "已经是最新版的库不允许再次备份/迁移")

    def test_backup_copy_is_a_usable_sqlite_file(self):
        data = self.root / "data"
        data.mkdir(parents=True)
        conn = sqlite3.connect(str(data / DB_FILENAME))
        conn.executescript(_V2_SCHEMA)
        conn.commit()
        conn.close()
        Database(self.root).close()
        backup = next((self.root / "backups").glob(
            "pre-v%d-*.sqlite3" % database_module.SCHEMA_VERSION))
        check = sqlite3.connect(str(backup))
        try:
            version = check.execute("PRAGMA user_version").fetchone()[0]
            rows = check.execute("SELECT doi FROM works").fetchall()
        finally:
            check.close()
        self.assertEqual(version, 2, "备份必须是迁移前的状态")
        self.assertEqual(rows, [("10.9/legacy",)])


_V2_SCHEMA = """
CREATE TABLE libraries (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
 root_path TEXT NOT NULL, relocatable INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE works (id INTEGER PRIMARY KEY AUTOINCREMENT, doi TEXT UNIQUE, isbn TEXT,
 kind TEXT NOT NULL, edition TEXT, title TEXT, first_author_family TEXT,
 bib_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE files (id INTEGER PRIMARY KEY AUTOINCREMENT, library_id TEXT NOT NULL,
 rel_path TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT,
 tech_state TEXT NOT NULL DEFAULT 'UNKNOWN', validator_version TEXT, validated_at TEXT,
 UNIQUE (library_id, rel_path));
CREATE TABLE work_files (id INTEGER PRIMARY KEY AUTOINCREMENT, work_id INTEGER NOT NULL,
 file_id INTEGER NOT NULL, library_id TEXT NOT NULL, is_primary INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL DEFAULT 'LINKED', UNIQUE (work_id, file_id));
CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, library_id TEXT NOT NULL,
 kind TEXT NOT NULL, stage TEXT NOT NULL, state TEXT NOT NULL,
 retry_count INTEGER NOT NULL DEFAULT 0, last_error_code TEXT, recovery_point TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE job_items (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL,
 doi_key TEXT NOT NULL, source TEXT, stage TEXT NOT NULL DEFAULT 'QUEUED', state TEXT NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, error_code TEXT, updated_at TEXT NOT NULL,
 UNIQUE (job_id, doi_key));
CREATE TABLE identity_evidence (id INTEGER PRIMARY KEY AUTOINCREMENT, work_id INTEGER,
 method TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL);
CREATE TABLE validation_cache (sha256 TEXT NOT NULL, validator_version TEXT NOT NULL,
 status TEXT NOT NULL, page_count INTEGER NOT NULL, has_text_layer INTEGER NOT NULL,
 is_image_scan INTEGER NOT NULL, anomalies_json TEXT NOT NULL, metadata_json TEXT NOT NULL,
 text_sample TEXT NOT NULL, checked_at TEXT NOT NULL,
 PRIMARY KEY (sha256, validator_version));
PRAGMA user_version = 2;
INSERT INTO libraries VALUES ('lib-a', 'A', 'X:/lib', 1, '2020', '2020');
INSERT INTO works (doi, kind, title, first_author_family, bib_json, created_at, updated_at)
 VALUES ('10.9/legacy', 'ARTICLE', 'Legacy Paper', 'Old', '{"year":1999}', '2020', '2020');
INSERT INTO files (library_id, rel_path, size_bytes, sha256)
 VALUES ('lib-a', 'old/legacy.pdf', 5, 'x');
INSERT INTO work_files (work_id, file_id, library_id) VALUES (1, 1, 'lib-a');
"""


class ShortLiveDatabaseAccess(unittest.TestCase):
    def test_gui_opens_without_a_blocking_quick_check(self):
        from litman.server import db_access  # noqa: PLC0415

        calls = []

        class _Fake:
            def __init__(self, root, **kwargs):
                calls.append(kwargs)
                self.kwargs = kwargs

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(db_access, "Database", _Fake):
            with db_access.short_db(Path(tmp)) as database:
                self.assertIsInstance(database, _Fake)
        self.assertEqual(calls, [{"verify": False}])

    def test_cli_keeps_the_default_verify_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp))
            try:
                self.assertEqual(db._verify_mode, "auto")
            finally:
                db.close()


class FtsSearch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"
        (self.root / "lib").mkdir(parents=True)
        db = Database(self.root)
        db.register_library("lib-a", "A", str(self.root / "lib"))
        for doi, title, family, year, rel in (
                ("10.1/alpha", "Deep Learning", "Zhang", 2020, "A/alpha.pdf"),
                ("10.1/beta", "Protein Folding", "Curie", 1999, "B/beta.pdf")):
            work = db.upsert_work(doi=doi, title=title, first_author_family=family,
                                  year=year)
            file_id = db.upsert_file(library_id="lib-a", rel_path=rel, size_bytes=4,
                                     sha256="c" * 64)
            db.link_work_file(work, file_id, "lib-a")
        db.close()

    def _total(self, query):
        payload = library_api._works_payload(self.root, "lib-a", query.casefold(),
                                             "all", 10, 0)
        self.assertIsNotNone(payload)
        return payload["total"]

    def test_every_existing_search_shape_still_matches(self):
        for needle, expected in (("alpha", 1), ("10.1/beta", 1), ("zhang", 1),
                                 ("2020", 1), ("beta.pdf", 1), ("nothing", 0)):
            with self.subTest(needle=needle):
                self.assertEqual(self._total(needle), expected)

    def test_mid_word_substring_falls_back_to_like(self):
        self.assertEqual(self._total("lpha"), 1, "FTS 前缀查不到中缀，必须回退 LIKE")
        self.assertEqual(self._total("rotein"), 1)

    def test_punctuation_only_query_does_not_reach_fts(self):
        self.assertIsNone(library_api._fts_query("- -"))
        self.assertIsNone(library_api._fts_query("   "))
        self.assertEqual(library_api._fts_query('a"b c'), '"ab"* "c"*')

    def test_limit_and_offset_apply_to_fts_results(self):
        payload = library_api._works_payload(self.root, "lib-a", "1", "all", 1, 1)
        self.assertEqual(payload["total"], 2)
        self.assertEqual(len(payload["items"]), 1)


if __name__ == "__main__":
    unittest.main()
