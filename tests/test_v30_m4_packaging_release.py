"""V3.0-M4：双入口打包、``v3.0.0`` 发版、便携同步脚本，以及 M3 打磨的离线验收。

守六件事：

1. **版本只在一个地方长大**：``__init__`` / ``pyproject`` / ``--version`` 三处
   必须同时是当前版本（Wave 24 起为 ``3.5.0``），避免打包出来的 EXE 自称旧版本；
2. **两个入口各走各的门**：无参数开窗、其余原样交给 CLI；
   frozen 时前端目录是 ``<exe 所在目录>/web``，开发时仍是 ``<repo>/ui/dist``；
3. **数据源诊断不再误报**：就绪的来源不把等价别名标成「缺失」，
   Elsevier 只缺机构 Token 时缺口指向 ``ELSEVIER_INSTTOKEN``，
   ``refresh_env=1`` 只在显式请求时补读注册表且绝不覆盖进程值、绝不回显原值；
4. **目录浏览是单层且被关在库根里**：不递归、面包屑正确、越界 403、
   不存在的目录 404，打开目录只经注入的 opener；
5. **同步脚本的红线**：``themes`` 是第 8 个受保护目录，界面同步脚本只动 ``web\\``；
6. **打包工具产出单一 COLLECT**：两个 EXE 共用一个 ``_internal``，
   静态前端是 ``web/`` 而不是冻进 ``_internal``；Wave 11 起按功能命名：
   ``LiteratureManager.exe``（GUI，无控制台）与 ``litman-cli.exe``（CLI）。

全程离线：没有下载、没有真实资源管理器、没有注册表读取（注入替身）、不重新打包。
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp import ClientSession  # noqa: E402

import litman  # noqa: E402
from litman import cli  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402

SECRET_SENTINEL = "sk-live-M4-MUST-NEVER-LEAK-9c41"
ENV_PREFIXES = (
    "UNPAYWALL_", "LM_UNPAYWALL_", "ELSEVIER_", "WILEY_", "TDM_",
    "CORE_", "BHL_", "OPENALEX_",
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise AssertionError("cannot load %s" % path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(name, None)
        raise
    return module


def _find_powershell():
    for name in ("powershell", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    for candidate in (
        r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        r"C:\Program Files\PowerShell\7\pwsh.exe",
    ):
        if Path(candidate).is_file():
            return candidate
    return None


POWERSHELL = _find_powershell()
WEB_SYNC = REPO / "tools" / "sync_portable_web.ps1"
DIST_SYNC = REPO / "tools" / "sync_portable_dist.ps1"
PROTECTED_DIRS = ("config", "data", "cache", "logs", "reports", "backups", "temp", "themes")


# --------------------------------------------------------------------------- #
# 1. 发版
# --------------------------------------------------------------------------- #


class ReleaseVersion(unittest.TestCase):
    def test_package_declares_current_version(self):
        # Wave 24 把版本推到 3.5.0（侧栏 Agent 裁决）；这里断言的是"包自己报的号"，
        # 不是某个历史值，所以下一次发版只需要改 __init__ / pyproject，tests
        # 不必再跟着改一遍。
        self.assertEqual(litman.__version__, "3.5.0")

    def test_pyproject_matches_package(self):
        data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["version"], litman.__version__)
        description = data["project"]["description"]
        self.assertIn("v3.5", description)
        self.assertIn("GUI", description)

    def test_cli_version_flag_prints_same_number(self):
        import contextlib
        import io

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit) as raised:
                cli.main(["--version"])
        self.assertEqual(raised.exception.code, 0)
        self.assertEqual(buffer.getvalue().strip(), "litman %s" % litman.__version__)


# --------------------------------------------------------------------------- #
# 2. 入口与 frozen 路径
# --------------------------------------------------------------------------- #


class WebDirResolution(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.launcher = _load_module("lm_m4_launcher", SRC / "litman" / "gui" / "launcher.py")

    def test_source_checkout_points_at_vite_output(self):
        self.assertEqual(self.launcher.default_web_dir(), REPO / "ui" / "dist")

    def test_frozen_build_points_next_to_the_executable(self):
        fake_exe = Path(tempfile.gettempdir()) / "lm_m4_portable" / "LiteratureManager.exe"
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", str(fake_exe)):
            self.assertEqual(self.launcher.default_web_dir(), fake_exe.parent / "web")

    def test_frozen_path_does_not_reuse_ui_dist_layout(self):
        fake_exe = Path(tempfile.gettempdir()) / "lm_m4_portable2" / "litman-cli.exe"
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", str(fake_exe)):
            resolved = self.launcher.default_web_dir()
        self.assertEqual(resolved.name, "web")
        self.assertNotIn("ui", resolved.parts)


class EntryDispatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.entry = _load_module("lm_m4_main", REPO / "main.py")

    def test_no_arguments_opens_the_window(self):
        calls = []
        with mock.patch("litman.gui.launcher.run",
                        side_effect=lambda root: calls.append(root) or 0), \
                mock.patch("litman.portable.default_portable_root",
                           return_value=Path("D:/Portable")):
            self.assertEqual(self.entry.main([]), 0)
        self.assertEqual(calls, [str(Path("D:/Portable"))])

    def test_other_arguments_are_forwarded_verbatim(self):
        argv = ["sources", "list", "--offline"]
        with mock.patch("litman.cli.main", return_value=7) as cli_main:
            self.assertEqual(self.entry.main(argv), 7)
        cli_main.assert_called_once_with(argv)

    def test_ui_entry_point_forwards_to_the_gui_launcher(self):
        with mock.patch("litman.gui.launcher.main", return_value=0) as gui_main, \
                mock.patch.object(sys, "argv",
                                  ["LiteratureManager.exe", "--browser", "--web-dir", "X"]):
            with self.assertRaises(SystemExit) as raised:
                runpy.run_path(str(REPO / "ui_main.py"), run_name="__main__")
        self.assertEqual(raised.exception.code, 0)
        gui_main.assert_called_once_with(["--browser", "--web-dir", "X"])


# --------------------------------------------------------------------------- #
# 共用：起一个真的 loopback server（但 opener / 注册表读取全是替身）
# --------------------------------------------------------------------------- #


class _ServerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.base_dir = base
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.opened: list = []
        # The registry reader is injected at build time: writing an AppKey onto a
        # frozen application is deprecated in aiohttp and will eventually fail.
        self.refresh_calls: list = []
        self._env_reader_impl = None

        def _env_reader(names):
            self.refresh_calls.append(list(names))
            if callable(self._env_reader_impl):
                return self._env_reader_impl(names)
            return {}

        from litman.server.app import start_server

        self.handle = await start_server(self.root, self.web, opener=self.opened.append,
                                         env_refresher=_env_reader)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)

    def headers(self) -> dict:
        return {"X-Litman-Token": self.token}

    async def call(self, method: str, path: str, *, json_body=None, params=None):
        async with self.session.request(method, self.base + path, json=json_body,
                                        params=params, headers=self.headers(),
                                        allow_redirects=False) as response:
            return response.status, await response.json()

    async def raw(self, method: str, path: str, *, params=None) -> str:
        async with self.session.request(method, self.base + path, params=params,
                                        headers=self.headers(),
                                        allow_redirects=False) as response:
            return await response.text()

    def db(self, fn):
        database = Database(self.root)
        try:
            return fn(database)
        finally:
            database.close()

    @staticmethod
    def source(body: dict, name: str) -> dict:
        for entry in body["sources"]:
            if entry["name"] == name:
                return entry
        raise AssertionError("source %r not listed" % name)


class EnvIsolation:
    """Keep the developer's real API keys out of the assertions."""

    def clear_env(self):
        self._saved_env = {}
        for name in list(os.environ):
            if name.upper().startswith(ENV_PREFIXES):
                self._saved_env[name] = os.environ.pop(name)

    def restore_env(self):
        for name in list(os.environ):
            if name.upper().startswith(ENV_PREFIXES) and name not in self._saved_env:
                os.environ.pop(name, None)
        os.environ.update(self._saved_env)


# --------------------------------------------------------------------------- #
# 3. 数据源诊断
# --------------------------------------------------------------------------- #


class SourceDiagnostics(_ServerCase, EnvIsolation):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.clear_env()
        self.addCleanup(self.restore_env)

    def install_refresher(self, values: dict):
        self._env_reader_impl = lambda names: dict(values)

    async def test_ready_source_does_not_flag_its_alias_as_missing(self):
        os.environ["UNPAYWALL_EMAIL"] = "reader@example.test"
        status, body = await self.call("GET", "/api/sources")
        self.assertEqual(status, 200, body)
        entry = self.source(body, "unpaywall")
        self.assertEqual(entry["missing_env"], [], "配了规范名就不该再报缺口")
        self.assertTrue(entry["effective_enabled"])

        env = {item["name"]: item for item in entry["env"]}
        self.assertTrue(env["UNPAYWALL_EMAIL"]["present"])
        self.assertTrue(env["UNPAYWALL_EMAIL"]["required"])
        self.assertFalse(env["UNPAYWALL_EMAIL"]["missing"])
        self.assertFalse(env["LM_UNPAYWALL_EMAIL"]["present"])
        self.assertFalse(
            env["LM_UNPAYWALL_EMAIL"]["missing"],
            "源已就绪时，未使用的等价别名不得标成「缺失」",
        )
        self.assertFalse(env["LM_UNPAYWALL_EMAIL"]["required"])

    async def test_alias_only_token_keeps_the_source_ready(self):
        os.environ["WILEY_TDM_CLIENT_TOKEN"] = "wiley-alias-token"
        status, body = await self.call("GET", "/api/sources")
        self.assertEqual(status, 200, body)
        entry = self.source(body, "wiley_tdm")
        self.assertEqual(entry["missing_env"], [])
        env = {item["name"]: item for item in entry["env"]}
        self.assertFalse(env["WILEY_TDM_TOKEN"]["present"])
        self.assertFalse(env["WILEY_TDM_TOKEN"]["missing"])
        self.assertTrue(env["WILEY_TDM_CLIENT_TOKEN"]["present"])

    async def test_elsevier_with_personal_key_only_points_at_insttoken(self):
        os.environ["ELSEVIER_API_KEY"] = "elsevier-personal-key"
        status, body = await self.call("GET", "/api/sources")
        self.assertEqual(status, 200, body)
        entry = self.source(body, "elsevier_tdm")
        self.assertEqual(entry["missing_env"], ["ELSEVIER_INSTTOKEN"])
        self.assertFalse(entry["effective_enabled"])

        env = {item["name"]: item for item in entry["env"]}
        self.assertTrue(env["ELSEVIER_API_KEY"]["present"])
        self.assertFalse(env["ELSEVIER_INSTTOKEN"]["present"])
        self.assertTrue(env["ELSEVIER_INSTTOKEN"]["missing"])
        self.assertFalse(env["ELSEVIER_INSTTOKEN"]["required"])

    async def test_refresh_env_fills_only_empty_entries_from_the_injected_reader(self):
        os.environ.pop("BHL_API_KEY", None)
        self.install_refresher({"BHL_API_KEY": SECRET_SENTINEL})
        text = await self.raw("GET", "/api/sources", params={"refresh_env": "1"})
        self.assertNotIn(SECRET_SENTINEL, text, "密钥原值绝不允许出现在响应里")
        body = json.loads(text)
        self.assertTrue(body["env_refreshed"])
        self.assertIn("BHL_API_KEY", body["env_refreshed_names"])
        self.assertEqual(os.environ.get("BHL_API_KEY"), SECRET_SENTINEL)
        # 刷新后第二轮列表必须已经看到这个变量
        entry = self.source(body, "bhl")
        env = {item["name"]: item for item in entry["env"]}
        self.assertTrue(env["BHL_API_KEY"]["present"])
        self.assertFalse(env["BHL_API_KEY"]["missing"])
        self.assertTrue(self.refresh_calls, "没有调用注入的读取器")
        self.assertIn("BHL_API_KEY", self.refresh_calls[0])

    async def test_refresh_env_never_overrides_a_process_value(self):
        os.environ["BHL_API_KEY"] = "process-value-wins"
        self.install_refresher({"BHL_API_KEY": "registry-value-loses"})
        await self.raw("GET", "/api/sources", params={"refresh_env": "1"})
        self.assertEqual(os.environ["BHL_API_KEY"], "process-value-wins")

    async def test_refresh_reports_only_the_names_it_actually_filled(self):
        os.environ["BHL_API_KEY"] = "already-set-by-the-user"
        self.install_refresher({"BHL_API_KEY": "ignored",
                                "CORE_API_KEY": "came-from-the-registry"})
        body = json.loads(await self.raw("GET", "/api/sources",
                                         params={"refresh_env": "1"}))
        self.assertNotIn("BHL_API_KEY", body["env_refreshed_names"],
                         "进程里已有值的变量不该被算作「从注册表补读」")
        self.assertIn("CORE_API_KEY", body["env_refreshed_names"])
        self.assertTrue(body["env_refreshed"])

    async def test_plain_listing_never_touches_the_registry(self):
        self.install_refresher({"BHL_API_KEY": SECRET_SENTINEL})
        status, body = await self.call("GET", "/api/sources")
        self.assertEqual(status, 200, body)
        self.assertEqual(self.refresh_calls, [], "普通 GET 不允许读取注册表")

    async def test_refresh_flag_accepts_only_explicit_truthy_values(self):
        self.install_refresher({"BHL_API_KEY": SECRET_SENTINEL})
        await self.raw("GET", "/api/sources", params={"refresh_env": "0"})
        self.assertEqual(self.refresh_calls, [])


# --------------------------------------------------------------------------- #
# 4. 文献库单层目录钻取
# --------------------------------------------------------------------------- #


class LibraryBrowse(_ServerCase):
    LIB_ID = "browse-lib"

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.library = self.base_dir / "Library Root"
        (self.library / "Sub A" / "Deep").mkdir(parents=True)
        (self.library / ".staging").mkdir()
        (self.library / "a.pdf").write_bytes(b"%PDF-1.4 first")
        (self.library / "B.PDF").write_bytes(b"%PDF-1.4 second")
        (self.library / "notes.txt").write_text("not a pdf", encoding="utf-8")
        (self.library / ".staging" / "hidden.pdf").write_bytes(b"%PDF-1.4 hidden")
        (self.library / "Sub A" / "c.pdf").write_bytes(b"%PDF-1.4 nested")
        (self.library / "Sub A" / "Deep" / "d.pdf").write_bytes(b"%PDF-1.4 deeper")

        status, body = await self.call("POST", "/api/libraries", json_body={
            "id": self.LIB_ID, "name": "Browse Lib", "path": str(self.library)})
        self.assertEqual(status, 201, body)
        self._index("a.pdf", doi="10.1000/m4.indexed")

    def _index(self, rel: str, *, doi: str) -> None:
        target = self.library / rel
        digest = hashlib.sha256(target.read_bytes()).hexdigest()

        def _run(database):
            work_id = database.upsert_work(
                doi=doi, kind="ARTICLE", title="Indexed Paper",
                first_author_family="Li", year=2021,
                bib={"authors": ["Li"], "year": 2021, "journal": "J. M4"})
            file_id = database.upsert_file(
                library_id=self.LIB_ID, rel_path=rel,
                size_bytes=target.stat().st_size, sha256=digest,
                mtime_ns=target.stat().st_mtime_ns)
            database.link_work_file(work_id, file_id, self.LIB_ID, is_primary=True)

        self.db(_run)

    async def test_root_listing_is_single_level_and_hides_internal_dirs(self):
        status, body = await self.call(
            "GET", "/api/libraries/%s/browse" % self.LIB_ID)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["rel_path"], "")
        self.assertEqual([item["name"] for item in body["dirs"]], ["Sub A"])
        self.assertEqual([item["name"] for item in body["files"]], ["a.pdf", "B.PDF"])
        self.assertEqual(body["breadcrumbs"],
                         [{"name": "库根", "rel_path": ""}])
        # 单层：下一层的 PDF 绝不能出现在根列表里
        listed = {item["rel_path"] for item in body["files"]}
        self.assertNotIn("Sub A/c.pdf", listed)
        self.assertNotIn("Sub A/Deep/d.pdf", listed)

    async def test_nested_path_reports_breadcrumbs_and_children(self):
        status, body = await self.call(
            "GET", "/api/libraries/%s/browse" % self.LIB_ID,
            params={"path": "Sub A"})
        self.assertEqual(status, 200, body)
        self.assertEqual([crumb["name"] for crumb in body["breadcrumbs"]],
                         ["库根", "Sub A"])
        self.assertEqual([crumb["rel_path"] for crumb in body["breadcrumbs"]],
                         ["", "Sub A"])
        self.assertEqual([item["name"] for item in body["dirs"]], ["Deep"])
        self.assertEqual([item["name"] for item in body["files"]], ["c.pdf"])

    async def test_indexed_pdf_is_marked_with_bibliographic_hint(self):
        status, body = await self.call(
            "GET", "/api/libraries/%s/browse" % self.LIB_ID)
        self.assertEqual(status, 200, body)
        files = {item["name"]: item for item in body["files"]}
        indexed = files["a.pdf"]
        self.assertTrue(indexed["indexed"])
        self.assertEqual(indexed["doi"], "10.1000/m4.indexed")
        self.assertEqual(indexed["title"], "Indexed Paper")
        self.assertEqual(indexed["year"], 2021)
        self.assertFalse(files["B.PDF"]["indexed"])
        self.assertIsNone(files["B.PDF"]["work_id"])

    async def test_path_traversal_and_absolute_paths_are_refused(self):
        for raw in ("../", "..", "Sub A/../..", "C:/Windows", "C:\\Windows", "/etc"):
            with self.subTest(path=raw):
                status, body = await self.call(
                    "GET", "/api/libraries/%s/browse" % self.LIB_ID,
                    params={"path": raw})
                self.assertEqual(status, 403, body)
                self.assertEqual(body["error"], "E_PATH_ESCAPE")

    async def test_missing_directory_is_404(self):
        status, body = await self.call(
            "GET", "/api/libraries/%s/browse" % self.LIB_ID,
            params={"path": "nope"})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_DIR_MISSING")

    async def test_unknown_library_is_404(self):
        status, body = await self.call("GET", "/api/libraries/ghost/browse")
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_LIBRARY_MISSING")

    async def test_open_dir_uses_the_injected_opener(self):
        status, body = await self.call(
            "POST", "/api/libraries/%s/open-dir" % self.LIB_ID, json_body={})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(Path(self.opened[0]).resolve(), self.library.resolve())

        status, body = await self.call(
            "POST", "/api/libraries/%s/open-dir" % self.LIB_ID,
            json_body={"rel_path": "Sub A"})
        self.assertEqual(status, 200, body)
        self.assertEqual(Path(self.opened[-1]).resolve(),
                         (self.library / "Sub A").resolve())

    async def test_open_dir_refuses_escape_before_calling_the_opener(self):
        status, body = await self.call(
            "POST", "/api/libraries/%s/open-dir" % self.LIB_ID,
            json_body={"rel_path": "../outside"})
        self.assertEqual(status, 403, body)
        self.assertEqual(body["error"], "E_PATH_ESCAPE")
        self.assertEqual(self.opened, [], "越界请求不允许触碰资源管理器")

    async def test_open_dir_on_missing_directory_is_404(self):
        status, body = await self.call(
            "POST", "/api/libraries/%s/open-dir" % self.LIB_ID,
            json_body={"rel_path": "nope"})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_DIR_MISSING")
        self.assertEqual(self.opened, [])


# --------------------------------------------------------------------------- #
# 5. 打包工具契约
# --------------------------------------------------------------------------- #


class PackagingTool(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = _load_module("lm_m4_build_tool",
                                REPO / "tools" / "build_portable_exe.py")

    def test_data_covers_every_non_python_resource(self):
        names = {source.name for source, _dest in self.tool.DATA}
        for expected in ("schema_v1.sql", "_vendor"):
            self.assertIn(expected, names, "打包清单缺少 %s" % expected)
        # Wave 11：store/ 与 tui/ 已整体删除，清单里不能再指向不存在的文件。
        for gone in ("schema.sql", "workbench.tcss"):
            self.assertNotIn(gone, names, "%s 已随模块删除" % gone)

    def test_excludes_drop_the_dead_scientific_stack(self):
        excluded = set(self.tool.EXCLUDES)
        for name in ("scipy", "numpy", "pandas", "PIL", "Pillow", "sqlalchemy",
                     "matplotlib", "tkinter", "textual", "rich", "pytest", "IPython",
                     "notebook", "jupyter", "pygments", "markdown_it", "linkify_it",
                     "uc_micro", "tree_sitter"):
            self.assertIn(name, excluded, "排除清单缺少 %s" % name)
        self.assertNotIn("pymupdf", excluded, "PDF 校验/抽取依赖不能被排除")

    def test_spec_builds_two_executables_in_one_collect(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.tool.write_spec(Path(tmp) / "LiteratureManager.spec")
            text = spec.read_text(encoding="utf-8")
        self.assertIn("main.py", text)
        self.assertIn("ui_main.py", text)
        self.assertIn("'LiteratureManager'", text)
        self.assertIn("'litman-cli'", text)
        self.assertNotIn("'LiteratureManagerUI'", text)
        self.assertEqual(text.count("COLLECT("), 1,
                         "只能有一个 COLLECT：两个 EXE 必须共用一个 _internal")
        self.assertIn("console=True", text)
        self.assertIn("console=False", text)
        self.assertIn("exclude_binaries=True", text)
        self.assertIn("excludes=EXCLUDES", text)

    def test_spec_names_both_entry_scripts_relative_to_the_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = self.tool.write_spec(Path(tmp) / "LiteratureManager.spec")
            text = spec.read_text(encoding="utf-8")
        self.assertIn('os.path.join(ROOT, "main.py")', text)
        self.assertIn('os.path.join(ROOT, "ui_main.py")', text)

    def test_sync_web_replaces_the_previous_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "ui-dist"
            (source / "assets").mkdir(parents=True)
            (source / "index.html").write_text("<html>new</html>", encoding="utf-8")
            (source / "assets" / "app.js").write_text("new", encoding="utf-8")
            dist = base / "dist" / "LiteratureManager"
            (dist / "web" / "assets").mkdir(parents=True)
            (dist / "web" / "stale.js").write_text("stale", encoding="utf-8")

            with mock.patch.object(self.tool, "WEB_SOURCE", source):
                info = self.tool.sync_web(dist)

            self.assertTrue((dist / "web" / "index.html").is_file())
            self.assertTrue((dist / "web" / "assets" / "app.js").is_file())
            self.assertFalse((dist / "web" / "stale.js").exists(), "旧文件必须清掉")
            self.assertEqual(info["web_files"], 2)


# --------------------------------------------------------------------------- #
# 6. 同步脚本
# --------------------------------------------------------------------------- #


class SyncScriptsStatic(unittest.TestCase):
    def test_dist_script_protects_eight_directories_including_themes(self):
        self.assertTrue(DIST_SYNC.is_file())
        text = DIST_SYNC.read_text(encoding="utf-8-sig")
        for name in PROTECTED_DIRS:
            self.assertIn("'" + name + "'", text, "保护清单缺少 %s" % name)
        self.assertIn("'themes'", text)
        raw = DIST_SYNC.read_bytes()
        self.assertEqual(raw[:3], b"\xef\xbb\xbf")
        self.assertNotEqual(raw[:6], b"\xef\xbb\xbf\xef\xbb\xbf")

    def test_web_script_is_bom_encoded_and_mirrors_only_web(self):
        self.assertTrue(WEB_SYNC.is_file(), "tools/sync_portable_web.ps1 缺失")
        raw = WEB_SYNC.read_bytes()
        self.assertEqual(raw[:3], b"\xef\xbb\xbf", "脚本缺少 UTF-8 BOM，PS 5.1 下中文会乱码")
        self.assertNotEqual(raw[:6], b"\xef\xbb\xbf\xef\xbb\xbf", "脚本存在重复 BOM")

        text = WEB_SYNC.read_text(encoding="utf-8-sig")
        for token in ("/MIR", "'/R:2'", "'/W:1'", "'/NFL'", "'/NDL'", "'/NP'",
                      "[switch]$SkipBuild", "[switch]$DryRun", "npm run build"):
            self.assertIn(token, text, "界面同步脚本缺少 %s" % token)
        for name in PROTECTED_DIRS:
            self.assertIn("'" + name + "'", text, "界面同步脚本没有声明 %s 为禁区" % name)
        self.assertIn("-ge 8", text, "未把 robocopy 退出码 8 及以上判为失败")


@unittest.skipUnless(POWERSHELL, "需要 Windows PowerShell 才能实测 robocopy 同步")
class WebSyncEndToEnd(unittest.TestCase):
    def setUp(self):
        self._src = tempfile.TemporaryDirectory()
        self._dst = tempfile.TemporaryDirectory()
        self.addCleanup(self._src.cleanup)
        self.addCleanup(self._dst.cleanup)
        self.src = Path(self._src.name)
        self.dst = Path(self._dst.name)

    def _seed(self):
        (self.src / "assets").mkdir(parents=True, exist_ok=True)
        (self.src / "index.html").write_text("<html>v3.0.0</html>", encoding="utf-8")
        (self.src / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
        (self.dst / "_internal").mkdir(parents=True, exist_ok=True)
        (self.dst / "LiteratureManager.exe").write_bytes(b"MZ-portable-3.0.0")
        (self.dst / "_internal" / "python311.dll").write_bytes(b"\x01" * 64)
        (self.dst / "web" / "assets").mkdir(parents=True, exist_ok=True)
        (self.dst / "web" / "index.html").write_text("<html>v2.10</html>", encoding="utf-8")
        (self.dst / "web" / "assets" / "legacy.js").write_text("old", encoding="utf-8")
        payloads = {
            "config/settings.json": '{"libraries": []}'.encode("utf-8"),
            "themes/custom/theme.css": b":root { --accent: #c33; }",
            "data/litman.sqlite3": b"SQLite format 3\x00" + b"D" * 32,
        }
        self.user_data = {}
        for rel, content in payloads.items():
            path = self.dst / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            self.user_data[rel] = content

    def _run(self, *extra):
        cmd = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", str(WEB_SYNC),
               "-Target", str(self.dst), "-Source", str(self.src), *extra]
        return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=300)

    def test_mirrors_web_and_leaves_everything_else_alone(self):
        self._seed()
        result = self._run("-SkipBuild")
        self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8", "replace"))

        self.assertIn("v3.0.0", (self.dst / "web" / "index.html").read_text(encoding="utf-8"))
        self.assertTrue((self.dst / "web" / "assets" / "app.js").is_file())
        self.assertFalse((self.dst / "web" / "assets" / "legacy.js").exists(),
                         "镜像没有清除上一版的前端文件")

        self.assertEqual((self.dst / "LiteratureManager.exe").read_bytes(),
                         b"MZ-portable-3.0.0")
        self.assertTrue((self.dst / "_internal" / "python311.dll").is_file())
        for rel, content in self.user_data.items():
            with self.subTest(file=rel):
                self.assertEqual((self.dst / rel).read_bytes(), content, "用户数据被改写")

    def test_dry_run_changes_nothing(self):
        self._seed()
        before = {path.relative_to(self.dst).as_posix(): path.read_bytes()
                  for path in self.dst.rglob("*") if path.is_file()}
        result = self._run("-SkipBuild", "-DryRun")
        self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8", "replace"))
        after = {path.relative_to(self.dst).as_posix(): path.read_bytes()
                 for path in self.dst.rglob("*") if path.is_file()}
        self.assertEqual(after, before, "预演模式改动了磁盘")

    def test_refuses_a_target_that_is_not_a_portable_root(self):
        self._seed()
        (self.dst / "LiteratureManager.exe").unlink()
        result = self._run("-SkipBuild")
        self.assertEqual(result.returncode, 2, "缺少 EXE 的目标目录未被拒绝")
        self.assertFalse((self.dst / "web" / "assets" / "app.js").exists())


@unittest.skipUnless(POWERSHELL, "需要 Windows PowerShell 才能实测 robocopy 同步")
class ThemesSurviveDistSync(unittest.TestCase):
    """端到端证明：第 8 个受保护目录 ``themes`` 在程序镜像时字节不变。"""

    def setUp(self):
        self._src = tempfile.TemporaryDirectory()
        self._dst = tempfile.TemporaryDirectory()
        self.addCleanup(self._src.cleanup)
        self.addCleanup(self._dst.cleanup)
        self.src = Path(self._src.name)
        self.dst = Path(self._dst.name)

    def test_custom_theme_files_are_untouched(self):
        (self.src / "_internal").mkdir(parents=True)
        (self.src / "LiteratureManager.exe").write_bytes(b"MZ-new-build")
        (self.src / "_internal" / "base_library.zip").write_bytes(b"PK\x03\x04" + b"A" * 40)
        # 程序区旧残留：镜像必须清掉它，才能证明 /MIR 真的生效了
        (self.dst / "_internal").mkdir(parents=True)
        (self.dst / "_internal" / "stale.dll").write_bytes(b"\x00" * 4)
        (self.dst / "LiteratureManager.exe").write_bytes(b"MZ-old-build")

        payloads = {
            "themes/custom/theme.json": b'{"id": "custom", "base": "dark"}',
            "themes/custom/theme.css": b":root { --accent: #123456; }",
            "config/settings.json": b'{"libraries": ["D:\\\\Papers"]}',
        }
        for rel, content in payloads.items():
            path = self.dst / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)

        result = subprocess.run(
            [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(DIST_SYNC), "-Source", str(self.src), "-Target", str(self.dst)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout.decode("utf-8", "replace"))

        for rel, content in payloads.items():
            with self.subTest(file=rel):
                self.assertEqual((self.dst / rel).read_bytes(), content,
                                 "受保护目录里的文件被镜像改写了")
        self.assertTrue((self.dst / "themes" / "custom").is_dir())
        self.assertFalse((self.dst / "_internal" / "stale.dll").exists(),
                         "程序区旧文件没有被清除，镜像可能未生效")
        self.assertEqual((self.dst / "LiteratureManager.exe").read_bytes(), b"MZ-new-build")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
