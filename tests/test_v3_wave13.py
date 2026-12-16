"""V3.1 Wave 13：架构模块拆分、CSS 模块化、DOFE Facade、文档与卫生收口。

四部分各守一条底线：

1. **``library_api`` 只是门面**：三个切片各自可独立导入，``library_api`` 把它们的
   每一个函数、类、常量都重新导出（外部与测试的旧导入一行都不用改），路由表与
   拆分前逐条相同，且 ``/plan`` 不会遮住 ``/plan/start``。
2. **样式表按层叠顺序拆开**：``app.css`` 只剩 ``@import``；每个 import 目标都存在、
   非空、不超过 700 行；把 import 原地展开后花括号配平、每条哨兵选择器仍在原处。
3. **``DOFE_v6`` 只经 ``dofe_facade``**：facade 里每个函数体就是一条 ``return``
   （没有行为），四个包外调用方都不再直接 import ``DOFE_v6``，而
   ``mock.patch.object(dofe_facade, "resolve")`` 依然是调用方看到的那一个。
4. **文档与卫生**：README / 帮助页不再出现已退役的 ``LiteratureManagerUI.exe`` 或
   ``--tui``；前三份门面文档不含本机个人路径；``.gitignore`` 收掉 ``node_modules/``。

全程离线：不联网、不打包、不读真实用户目录。
"""

from __future__ import annotations

import ast
import importlib
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.adoption import run_adoption  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery import DOFE_v6, dofe_facade  # noqa: E402
from litman.portable import init_portable_root  # noqa: E402
from litman.server import library_api  # noqa: E402
from litman.server.library_adopt_api import AdoptManager  # noqa: E402
from tests.style_source import read_stylesheet  # noqa: E402

STYLES = REPO / "ui" / "src" / "styles"
SLICES = ("library_shared", "library_browse_api", "library_plan_api",
          "library_adopt_api")


def _module(name: str):
    return importlib.import_module("litman.server." + name)


def _defined_in(module) -> set:
    """Names this module *defines* (functions, classes), not ones it imports."""
    found = set()
    for name, obj in vars(module).items():
        if name.startswith("__"):
            continue
        owner = getattr(obj, "__module__", None)
        if owner == module.__name__ and callable(obj):
            found.add(name)
    return found


# --------------------------------------------------------------------------- #
# Part 1 — library_api: 三个切片 + 门面
# --------------------------------------------------------------------------- #


class LibraryApiSplitTests(unittest.TestCase):
    def test_the_facade_is_small_and_the_slices_are_not(self):
        facade = (SRC / "litman" / "server" / "library_api.py")
        self.assertLess(len(facade.read_text(encoding="utf-8").splitlines()), 260,
                        "门面又长回去了：功能应当落在切片里")
        for name in SLICES:
            path = SRC / "litman" / "server" / (name + ".py")
            self.assertTrue(path.is_file(), name)
            if name == "library_shared":
                # Wave 45A 把 _json/_read_json/_db_status/_db_failure 收口到
                # server/http_utils.py，library_shared 从 95 行瘦身到 73 行，
                # 旧的 >80 阈值只断言"抄来的辅助函数还在"，已过时；改为守住
                # 它仍是独立切片，并断言公共辅助模块真实存在且非空。
                self.assertGreater(len(path.read_text(encoding="utf-8").splitlines()),
                                   40, name)
                continue
            self.assertGreater(len(path.read_text(encoding="utf-8").splitlines()), 80, name)
        http_utils = SRC / "litman" / "server" / "http_utils.py"
        self.assertTrue(http_utils.is_file(), "http_utils.py 必须存在")
        self.assertGreater(len(http_utils.read_text(encoding="utf-8").splitlines()),
                           60, "http_utils.py 不应是空壳")

    def test_every_slice_is_importable_on_its_own(self):
        for name in SLICES:
            module = _module(name)
            self.assertTrue(module.__doc__, "%s 缺少模块说明" % name)

    def test_the_facade_reexports_every_symbol_a_slice_defines(self):
        missing = []
        for name in SLICES:
            module = _module(name)
            for symbol in sorted(_defined_in(module)):
                if symbol == "add_routes":
                    continue
                if not hasattr(library_api, symbol):
                    missing.append("%s.%s" % (name, symbol))
        self.assertEqual(missing, [], "门面漏了导出：%s" % missing)

    def test_the_facade_reexports_every_constant_callers_quote(self):
        constants = (
            "LIBRARY_ID_RE", "WORK_STATES", "DEFAULT_LIMIT", "MAX_LIMIT",
            "PLAN_KINDS", "PLAN_FILE_RE", "PROBE_BUDGET_SECONDS", "PROBE_MAX_PATHS",
            "PROBE_SKIP_DIRS", "MISSING_STAT_BUDGET_FILES",
            "ROOT", "OPENER", "ADOPT",
        )
        for constant in constants:
            self.assertTrue(hasattr(library_api, constant), constant)
        self.assertIn("add_routes", library_api.__all__)
        self.assertIn("default_opener", library_api.__all__)
        for symbol in library_api.__all__:
            self.assertTrue(hasattr(library_api, symbol), symbol)

    def test_the_route_table_is_the_same_as_before_the_split(self):
        root = Path(tempfile.mkdtemp())
        app = web.Application()
        library_api.add_routes(app, root, opener=lambda path: None)
        table = {(route.method, route.resource.canonical)
                 for route in app.router.routes() if route.method != "HEAD"}
        self.assertEqual(table, {
            ("POST", "/api/libraries"),
            # V3.4-W20：取消登记。只删登记与索引，绝不删硬盘文件。
            ("DELETE", "/api/libraries/{lib_id}"),
            ("GET", "/api/libraries/adopt/status"),
            ("POST", "/api/libraries/adopt/cancel"),
            ("POST", "/api/libraries/plans/open"),
            ("GET", "/api/libraries/{lib_id}/unindexed-probe"),
            ("POST", "/api/libraries/{lib_id}/adopt"),
            ("GET", "/api/libraries/{lib_id}/works"),
            ("GET", "/api/libraries/{lib_id}/browse"),
            ("POST", "/api/libraries/{lib_id}/open-file"),
            ("POST", "/api/libraries/{lib_id}/open-dir"),
            # V4.3.1 Wave 47A：从某库移除选中文献记录（只删索引行，磁盘 PDF 原样
            # 保留）。这条断言原本钉的是「拆分前后路由表逐字一致」，它过时的地方
            # 只在「表里多不多东西」——多出来的正是 47A 有意新增的索引维护入口。
            ("POST", "/api/libraries/{lib_id}/works/remove"),
            ("POST", "/api/libraries/{lib_id}/plan"),
            ("POST", "/api/libraries/{lib_id}/plan/start"),
            ("POST", "/api/libraries/{lib_id}/apply"),
            ("POST", "/api/libraries/{lib_id}/apply/start"),
            # V4.3.1 Wave 42A：跨库迁移两条新路由。这条断言原本钉的是"V3 切片
            # 前后路由表逐字一致"，它过时的地方只在于"表里多不多东西"——多出来
            # 的正是 42A 有意新增的迁移入口（`/api/library/` 单数，与
            # `/api/libraries/{id}` 的"某库内部操作"刻意区分），不是回归。
            ("POST", "/api/library/migrate/plan"),
            ("POST", "/api/library/migrate/execute"),
        })

    def test_the_twin_start_routes_are_declared_after_their_base_route(self):
        root = Path(tempfile.mkdtemp())
        app = web.Application()
        library_api.add_routes(app, root, opener=lambda path: None)
        order = [route.resource.canonical for route in app.router.routes()]
        for base in ("/api/libraries/{lib_id}/plan", "/api/libraries/{lib_id}/apply"):
            self.assertLess(order.index(base), order.index(base + "/start"), base)


class LibraryApiRoutingTests(unittest.IsolatedAsyncioTestCase):
    """Literal paths must still reach their handler, not a ``{lib_id}`` pattern."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        app = web.Application()
        library_api.add_routes(app, Path(self._tmp.name), opener=lambda path: None)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_adopt_status_is_not_swallowed_by_a_library_id(self):
        response = await self.client.get("/api/libraries/adopt/status")
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertIn("running", payload)

    async def test_plans_open_reaches_its_own_digest_check(self):
        response = await self.client.post("/api/libraries/plans/open",
                                          json={"plan_sha256": "not-a-digest"})
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "E_PLAN_DIGEST")

    async def test_plan_rejects_an_unknown_kind_before_touching_the_db(self):
        response = await self.client.post("/api/libraries/lib-a/plan",
                                          json={"kind": "shred"})
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "E_PLAN_KIND")

    async def test_plan_start_is_a_separate_endpoint(self):
        response = await self.client.post("/api/libraries/lib-a/plan/start",
                                          json={"kind": "shred"})
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "E_PLAN_KIND")

    async def test_apply_still_demands_a_full_digest(self):
        response = await self.client.post("/api/libraries/lib-a/apply", json={})
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "E_PLAN_DIGEST")


# --------------------------------------------------------------------------- #
# Part 2 — 样式表模块化
# --------------------------------------------------------------------------- #

EXPECTED_CASCADE = ["shell", "controls", "themes", "help", "terminal", "pipeline",
                    # V4.4 Wave 50A：pipeline.css 的尾部（Stage-3 / Stage-2 诊断）。
                    "stage3",
                    "library",
                    # V4.4 Wave 50A：library.css 中段的通用弹窗规则。
                    "modals",
                    "workspace",
                    # V4.4 Wave 50A：workspace.css 的尾部（安全网与状态分布卡）。
                    "dist",
                    "pages",
                    # V4.4 Wave 50A：pages.css 的尾部（入库面板 / 分页条 / MCP 卡）。
                    "panels",
                    "discover", "appearance",
                    # V4.4 Wave 50A：appearance.css 的尾部（音效与动效段）。
                    "appearance-extra",
                    "tasks",
                    # V4.3 Wave 40B：下载加速 / 外部下载器 / 断点续跑 / L2 门控区。
                    # 排在 fluent 之前——fluent 必须留在最后（见 test_v4_ui_governance）。
                    "downloaders",
                    # V4.5 Wave 55：发现页一框式文献全景检索（search.css）。
                    # 同样排在 fluent 之前：新类名与增强层零交集。
                    "search",
                    # V4.0 Wave 26：Fluent 2 材质/动效/弹层，必须留在最后（增强层）。
                    "fluent"]


def _strip_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


class StyleModulesTests(unittest.TestCase):
    def test_the_entry_point_is_only_an_import_list(self):
        entry = (STYLES / "app.css").read_text(encoding="utf-8")
        body = _strip_comments(entry)
        self.assertNotIn("{", body, "app.css 里出现了真正的规则：顺序即层叠，不能放规则")
        imports = re.findall(r'@import\s+"([^"]+)";', body)
        self.assertEqual(imports, ["./%s.css" % name for name in EXPECTED_CASCADE])

    def test_every_import_target_exists_and_is_not_empty(self):
        for name in EXPECTED_CASCADE:
            path = STYLES / (name + ".css")
            self.assertTrue(path.is_file(), name)
            self.assertGreater(len(path.read_text(encoding="utf-8").splitlines()), 40, name)

    def test_no_module_is_still_a_blob(self):
        for name in EXPECTED_CASCADE:
            lines = len((STYLES / (name + ".css")).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, 700, "%s.css 又变成一整块了（%d 行）" % (name, lines))

    def test_no_stylesheet_is_orphaned(self):
        entry = (STYLES / "app.css").read_text(encoding="utf-8")
        imported = set(re.findall(r'@import\s+"\./([^"]+)\.css";', entry))
        main = (REPO / "ui" / "src" / "main.tsx").read_text(encoding="utf-8")
        # ``base.css`` is deliberately outside the app cascade: main.tsx loads it
        # first so the tokens exist before the shell rules arrive.
        from_main = set(re.findall(r'import\s+"\./styles/([^"]+)\.css";', main))
        present = {path.stem for path in STYLES.glob("*.css")} - {"app"}
        self.assertEqual(present, imported | (from_main - {"app"}),
                         "有样式文件没被任何入口引用，或引用了一个不存在的")

    def test_the_expansion_keeps_every_rule_in_place(self):
        css = read_stylesheet(STYLES / "app.css")
        self.assertEqual(css.count("{"), css.count("}"), "展开后花括号不配平")
        self.assertGreater(css.count("{"), 500, "规则数量骤降，说明有文件没被展开")
        for sentinel in (".content {", ".terminal {", ".ctx-menu", ".modal-error",
                         ".settings-shell {", "@keyframes activity-slide",
                         ".grid-cell-body > .card.tight"):
            self.assertEqual(css.count(sentinel), 1, sentinel)

    def test_the_expansion_has_no_import_left(self):
        body = _strip_comments(read_stylesheet(STYLES / "app.css"))
        self.assertNotIn("@import", body)

    def test_the_built_stylesheet_inlines_every_module(self):
        assets = sorted((REPO / "ui" / "dist" / "assets").glob("index-*.css"))
        if not assets:
            self.skipTest("ui/dist 尚未构建")
        built = assets[0].read_text(encoding="utf-8")
        self.assertNotIn("@import", built)
        for sentinel in (".ctx-menu", ".modal-error", ".plan-options", ".task-bar"):
            self.assertIn(sentinel, built)


# --------------------------------------------------------------------------- #
# Part 3 — DOFE facade
# --------------------------------------------------------------------------- #

FACADE_CALLS = ("tidy_doi", "is_doi", "extract_dois", "with_arxiv_dois",
                "split_reference_entries", "parse_references", "make_reference",
                "title_similarity", "has_bib_locator", "client_for", "resolve")


class DofeFacadeTests(unittest.TestCase):
    def test_the_interface_is_narrow_and_declared(self):
        self.assertEqual(set(dofe_facade.__all__),
                         set(FACADE_CALLS) | {"DOI_RE", "Reference", "Result"})
        for name in dofe_facade.__all__:
            self.assertTrue(hasattr(dofe_facade, name), name)

    def test_no_behaviour_lives_in_the_facade(self):
        tree = ast.parse((SRC / "litman" / "discovery" / "dofe_facade.py")
                         .read_text(encoding="utf-8"))
        bodies = {node.name: node.body for node in ast.walk(tree)
                  if isinstance(node, ast.FunctionDef)}
        for name in FACADE_CALLS:
            body = [item for item in bodies[name]
                    if not isinstance(item, ast.Expr) or not isinstance(
                        item.value, ast.Constant)]
            self.assertEqual(len(body), 1, "%s 里有逻辑，facade 只该转发" % name)
            self.assertIsInstance(body[0], ast.Return, name)

    def test_the_types_are_the_real_classes(self):
        self.assertIs(dofe_facade.Reference, DOFE_v6.Reference)
        self.assertIs(dofe_facade.Result, DOFE_v6.Result)
        self.assertIs(dofe_facade.DOI_RE, DOFE_v6.DOI_RE)
        reference = dofe_facade.Reference("1", "raw", "A title", "Doe", 2001, [])
        self.assertIsInstance(reference, DOFE_v6.Reference)

    def test_it_forwards_behaviour_identically(self):
        samples = ["10.1093/bioinformatics/btad123", "arxiv:1409.0473",
                   "see 10.1371/journal.pone.0000308 and 10.1038/nature12373",
                   "not an identifier", ""]
        for sample in samples:
            self.assertEqual(dofe_facade.is_doi(sample), DOFE_v6.is_doi(sample), sample)
            self.assertEqual(dofe_facade.tidy_doi(sample), DOFE_v6.tidy_doi(sample), sample)
            self.assertEqual(dofe_facade.extract_dois(sample),
                             DOFE_v6.extract_dois(sample), sample)
        left = "Deep learning for protein structure prediction"
        right = "Deep learning for protein folding"
        self.assertAlmostEqual(dofe_facade.title_similarity(left, right),
                               DOFE_v6.title_similarity(left, right))
        entry = "1. G. Hodgson, Mar. Pollut. Bull. 38, 345 (1999)."
        made = dofe_facade.make_reference("1", entry)
        self.assertIsInstance(made, DOFE_v6.Reference)
        self.assertEqual(made.number, "1")
        self.assertEqual([ref.title for ref in dofe_facade.parse_references(entry)],
                         [ref.title for ref in DOFE_v6.parse_references(entry)])

    def test_patching_the_facade_is_what_the_orchestrator_sees(self):
        from litman.pipeline import orchestrator  # noqa: PLC0415

        self.assertIs(orchestrator.dofe, dofe_facade)
        with mock.patch.object(dofe_facade, "resolve", return_value="stub") as patched:
            self.assertIs(orchestrator.dofe.resolve("ref", "client"), "stub")
        self.assertTrue(patched.called)

    def test_no_caller_imports_the_implementation_any_more(self):
        callers = ("src/litman/adoption/extract.py", "src/litman/adoption/enrich.py",
                   "src/litman/pipeline/orchestrator.py",
                   "src/litman/discovery/pdf_title.py")
        for rel in callers:
            tree = ast.parse((REPO / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.Import):
                    module, names = "", [alias.name for alias in node.names]
                else:
                    continue
                for text in [module] + names:
                    self.assertNotIn("DOFE_v6", text,
                                     "%s 仍然直接 import 了实现" % rel)
            self.assertIn("dofe_facade", (REPO / rel).read_text(encoding="utf-8"), rel)

    def test_the_implementation_is_untouched(self):
        lines = len((SRC / "litman" / "discovery" / "DOFE_v6.py")
                    .read_text(encoding="utf-8").splitlines())
        self.assertGreater(lines, 2500, "DOFE_v6 被重写了？Wave 13 只加门面，不动实现")


# --------------------------------------------------------------------------- #
# Wave 13.1 — `running` belongs to the job, not to a phase
# --------------------------------------------------------------------------- #


class AdoptRunningStateTests(unittest.TestCase):
    """Phase A ends with ``running=False``; the *job* does not.

    Before 13.1 that closing snapshot was copied straight through, so the panel
    hid the bar in the B1/B2 window and unlocked a start button that could only
    answer ``409 E_ADOPT_BUSY``. The invariant is one sentence: a snapshot may
    not say ``running=False`` while ``finished_at`` is still ``None``.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_the_manager_ignores_a_child_phase_that_says_it_is_over(self):
        manager = AdoptManager()
        manager._state.update({"running": True, "finished_at": None, "phase": "A"})
        manager._on_progress({"running": False, "finished_at": None, "phase": "A",
                              "processed": 7, "total": 7})
        snapshot = manager.snapshot()
        self.assertTrue(snapshot["running"], "子阶段不得替任务宣告结束")
        self.assertIsNone(snapshot["finished_at"])
        self.assertEqual(snapshot["processed"], 7, "计数器仍然要透传")

    def test_the_manager_still_accepts_the_real_finish(self):
        manager = AdoptManager()
        manager._state.update({"running": False, "finished_at": "2026-01-01T00:00:00+00:00"})
        manager._on_progress({"cancelled": True, "report_path": "r.json"})
        snapshot = manager.snapshot()
        self.assertFalse(snapshot["running"])
        self.assertTrue(snapshot["cancelled"])
        self.assertEqual(snapshot["report_path"], "r.json")

    def test_running_stays_true_across_both_b_phases(self):
        seen: list = []
        result = run_adoption(
            self.db, self.paths.root, "lib-a",
            enrich_bib=True, resolve_doi=True, write_report=False,
            http_client=object(), polite_delay=0.0,
            on_progress=lambda snapshot: seen.append(dict(snapshot)))

        self.assertTrue(result["ok"])
        phases = [snapshot.get("phase") for snapshot in seen]
        self.assertIn("B1", phases)
        self.assertIn("B2", phases)
        for phase in ("A", "B1", "B2"):
            states = {snapshot.get("running")
                      for snapshot in seen if snapshot.get("phase") == phase}
            self.assertEqual(states, {True}, "%s 阶段出现过 running=False" % phase)
        self.assertFalse(seen[-1]["running"], "最后一次回调必须宣告结束")

        # The tearing window is exactly "finished=False while not finished".
        for index, snapshot in enumerate(seen):
            if snapshot.get("running") is False:
                self.assertEqual(index, len(seen) - 1,
                                 "running=False 只允许出现在最后一条回调里")

    def test_enrich_only_is_also_guarded(self):
        seen: list = []
        run_adoption(self.db, self.paths.root, "lib-a", enrich_bib=True,
                     enrich_only=True, write_report=False, http_client=object(),
                     polite_delay=0.0,
                     on_progress=lambda snapshot: seen.append(dict(snapshot)))
        self.assertTrue(seen)
        for snapshot in seen[:-1]:
            self.assertTrue(snapshot.get("running"), snapshot.get("phase"))


# --------------------------------------------------------------------------- #
# Part 4 — 文档与卫生
# --------------------------------------------------------------------------- #


class DocumentationTests(unittest.TestCase):
    def test_the_front_door_docs_drop_the_retired_names(self):
        for rel in ("README.md", "README.en.md"):
            text = (REPO / rel).read_text(encoding="utf-8")
            self.assertNotIn("LiteratureManagerUI.exe", text, rel)
            self.assertNotIn("--tui", text, rel)
            self.assertNotIn("litman tui", text, rel)
            self.assertIn("litman-cli.exe", text, rel)

    def test_the_quick_start_no_longer_installs_the_tui_extra(self):
        text = (REPO / "docs" / "快速开始.md").read_text(encoding="utf-8")
        self.assertNotIn('pip install -e ".[tui]"', text)
        self.assertNotIn("启动 TUI", text)
        self.assertIn("litman ui", text)

    def test_the_help_page_explains_the_v31_behaviour(self):
        text = (REPO / "ui" / "src" / "pages" / "HelpPage.tsx").read_text(encoding="utf-8")
        self.assertNotIn("TUI", text)
        for phrase in ("严格规范重命名", "E_METADATA_MISMATCH", "中止"):
            self.assertIn(phrase, text, phrase)

    def test_the_new_help_strings_have_english(self):
        en = (REPO / "ui" / "src" / "i18n" / "en.ts").read_text(encoding="utf-8")
        help_page = (REPO / "ui" / "src" / "pages" / "HelpPage.tsx").read_text(
            encoding="utf-8")
        for question in ("文献库会不会被自动整理弄乱？",
                         "为什么整理计划里有些文件一条动作都没有？",
                         "入库时提示 E_METADATA_MISMATCH 是什么意思？",
                         "长任务能中途停止吗？"):
            self.assertIn(question, help_page, question)
            self.assertEqual(en.count(question), 1, "%s 缺英文词条" % question)

    def test_the_front_door_docs_carry_no_local_paths(self):
        for rel in ("README.md", "README.en.md", "docs/快速开始.md"):
            text = (REPO / rel).read_text(encoding="utf-8")
            for marker in ("__Matters__", "PapersBack", "C:\\\\Users", "/home/"):
                self.assertNotIn(marker, text, "%s 含本机路径 %s" % (rel, marker))

    def test_gitignore_keeps_node_modules_out(self):
        text = (REPO / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("\nnode_modules/\n", text)
        self.assertIn("\nbuild/\n", text)
        self.assertIn("\ndist/\n", text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
