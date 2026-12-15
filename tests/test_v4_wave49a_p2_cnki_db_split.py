"""Wave 49A (P2 架构重构第一波) — CNKI / Database 拆分层与 text_utils 收口。

全部离线：只用临时目录与内存对象；不读写任何用户目录、Zotero、网络，不触碰
``ui/``。测试同时钉住拆分后的模块边界、兼容门面、mock 锚点与冷启动惰性导入。
"""

from __future__ import annotations

import ast
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from litman import text_utils  # noqa: E402
from litman.acquisition import (  # noqa: E402
    cnki_cdp,
    cnki_parser,
    cnki_scripts,
    cnki_tasks,
)
from litman.archive import archiver, metadata_guard, zh_pinyin  # noqa: E402
from litman.adoption import adopt, enrich, extract  # noqa: E402
from litman.acquisition import temp_workspace  # noqa: E402
from litman.db import (  # noqa: E402
    database,
    db_helpers,
    db_jobs_mixin,
    db_works_mixin,
)
from litman.discovery import (  # noqa: E402
    DOFE_v6,
    adjudication,
    cn_parser,
    cn_sources,
    dofe_facade,
)
from litman.integrations import zotero  # noqa: E402
from litman.pipeline import checkpoint  # noqa: E402
from litman.validation import identity  # noqa: E402


def _lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


# --------------------------------------------------------------------------- #
# 1. cnki_cdp.py 拆分
# --------------------------------------------------------------------------- #
class CnkiSplitTests(unittest.TestCase):
    def test_facade_is_small_and_slices_carry_the_implementation(self):
        self.assertLessEqual(_lines(SRC / "litman/acquisition/cnki_cdp.py"), 250)
        self.assertGreater(_lines(SRC / "litman/acquisition/cnki_scripts.py"), 250)
        self.assertGreater(_lines(SRC / "litman/acquisition/cnki_parser.py"), 500)
        self.assertGreater(_lines(SRC / "litman/acquisition/cnki_tasks.py"), 800)

    def test_facade_reexports_every_declared_symbol(self):
        expected = {
            "BLOCK_CAPTCHA", "BLOCK_LOGIN", "BLOCK_PAYWALL", "BLOCK_RATE_LIMIT",
            "CNKI_HOSTS", "CnkiEnrichManager", "CnkiError", "CnkiStage3Manager",
            "JS_EXTRACT_SEARCH_RESULTS", "JS_PAGE_DIAGNOSTIC",
            "TITLE_MATCH_THRESHOLD", "capture_cnki_tab",
            "cnki_item_to_bib_record", "cnki_search_url",
            "detect_cnki_block_signal", "is_cnki_candidate_item",
            "parse_cnki_id_from_url", "pick_cnki_match",
        }
        self.assertEqual(set(cnki_cdp.__all__), expected)
        self.assertEqual(len(cnki_cdp.__all__), len(expected))
        for name in cnki_cdp.__all__:
            self.assertTrue(hasattr(cnki_cdp, name), name)

    def test_private_and_test_dependency_symbols_are_still_reachable(self):
        for name in ("JS_DOWNLOAD_BUTTONS", "JS_BODY_TEXT", "JS_SEARCH_ROWS",
                     "JS_DETAIL", "JS_PAGE_NO", "JS_NEXT_PAGE", "_click_js",
                     "_eval_click", "_resolve_delays", "_item_result_view",
                     "_item_view", "_overlay_block", "_rename_download",
                     "RENDER_TIMEOUT", "RENDER_POLL", "PDF_TIMEOUT",
                     "STATE_IDLE", "STATE_RUNNING", "STATE_USER_PAUSED",
                     "STATE_PAUSED", "STATE_DONE", "STATE_STOPPED",
                     "STATE_ERROR", "STEP_IDLE", "STEP_WAITING_RENDER",
                     "STEP_PAUSED", "_CnkiTaskBase"):
            self.assertTrue(hasattr(cnki_cdp, name), name)

    def test_each_symbol_comes_from_the_slice_that_owns_it(self):
        self.assertIs(cnki_cdp._click_js, cnki_scripts._click_js)
        self.assertIs(cnki_cdp.JS_DOWNLOAD_BUTTONS, cnki_scripts.JS_DOWNLOAD_BUTTONS)
        self.assertIs(cnki_cdp.detect_cnki_block_signal,
                      cnki_parser.detect_cnki_block_signal)
        self.assertIs(cnki_cdp.parse_cnki_id_from_url,
                      cnki_parser.parse_cnki_id_from_url)
        self.assertIs(cnki_cdp.capture_cnki_tab, cnki_parser.capture_cnki_tab)
        self.assertIs(cnki_cdp.CnkiEnrichManager, cnki_tasks.CnkiEnrichManager)
        self.assertIs(cnki_cdp.CnkiStage3Manager, cnki_tasks.CnkiStage3Manager)
        self.assertIs(cnki_cdp._item_result_view, cnki_tasks._item_result_view)

    def test_facade_defines_no_business_implementation(self):
        tree = ast.parse((SRC / "litman/acquisition/cnki_cdp.py")
                         .read_text(encoding="utf-8"))
        top_defs = {node.name for node in tree.body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                         ast.ClassDef))}
        self.assertEqual(top_defs, {"_CnkiFacadeModule"})

    def test_monkeypatching_the_facade_still_reaches_the_slices(self):
        original = cnki_parser._resolve_delays
        sentinel = lambda *_a, **_k: (3.0, 4.0)  # noqa: E731
        with mock.patch.object(cnki_cdp, "_resolve_delays", sentinel):
            self.assertIs(cnki_parser._resolve_delays, sentinel)
            self.assertIs(cnki_tasks._resolve_delays, sentinel)
        self.assertIs(cnki_parser._resolve_delays, original)

    def test_representative_behaviour_is_unchanged(self):
        self.assertIsNone(cnki_cdp.detect_cnki_block_signal(
            "https://kns.cnki.net/x", "中国知网-检索结果", "高级检索 登录 注册"))
        reason, _detail = cnki_cdp.detect_cnki_block_signal(
            "https://kns.cnki.net/x", "安全验证", "请登录后拖动滑块完成验证")
        self.assertEqual(reason, cnki_cdp.BLOCK_CAPTCHA)
        self.assertEqual(
            cnki_cdp.parse_cnki_id_from_url(
                "https://kns.cnki.net/kcms2/article/abstract?v=abc&dbname=CDFD2023"
                "&filename=1023123456.nh"),
            "CDFD:1023123456.nh")
        self.assertTrue(cnki_cdp._click_js({"id": "pdfDown"}).startswith(
            "/*LM_CNKI_CLICK*/"))
        self.assertIn("kw=", cnki_cdp.cnki_search_url("深度学习"))


# --------------------------------------------------------------------------- #
# 2. database.py 拆分
# --------------------------------------------------------------------------- #
class DatabaseSplitTests(unittest.TestCase):
    def test_facade_and_mixins_are_split_into_reasonable_sizes(self):
        self.assertLessEqual(_lines(SRC / "litman/db/database.py"), 600)
        self.assertGreater(_lines(SRC / "litman/db/db_helpers.py"), 400)
        self.assertGreater(_lines(SRC / "litman/db/db_works_mixin.py"), 300)
        self.assertGreater(_lines(SRC / "litman/db/db_jobs_mixin.py"), 300)

    def test_database_combines_the_two_mixins(self):
        self.assertTrue(issubclass(database.Database, db_works_mixin._WorksMixin))
        self.assertTrue(issubclass(database.Database, db_jobs_mixin._JobsMixin))
        mro = database.Database.__mro__
        self.assertLess(mro.index(db_works_mixin._WorksMixin),
                        mro.index(db_jobs_mixin._JobsMixin))

    def test_methods_live_in_the_expected_slice(self):
        self.assertIn("upsert_work", db_works_mixin._WorksMixin.__dict__)
        self.assertIn("remove_library_works", db_works_mixin._WorksMixin.__dict__)
        self.assertIn("sync_work_fts", db_works_mixin._WorksMixin.__dict__)
        self.assertIn("dismiss_job_items", db_jobs_mixin._JobsMixin.__dict__)
        self.assertIn("create_job", db_jobs_mixin._JobsMixin.__dict__)
        self.assertIn("prepare_file_operation", db_jobs_mixin._JobsMixin.__dict__)
        self.assertIn("_acquire_lock", database.Database.__dict__)
        self.assertIn("_apply_schema", database.Database.__dict__)
        self.assertIn("tx", database.Database.__dict__)

    def test_module_level_symbols_are_all_reexported(self):
        for name in ("DB_FILENAME", "LOCK_FILENAME", "STALE_LOCK_SECONDS",
                     "SCHEMA_VERSION", "INDEX_GOVERNANCE_SQL", "FTS_TABLE",
                     "CJK_FTS_TABLE", "WORK_V4_COLUMNS", "STRONG_EXTERNAL_KEYS",
                     "EXTERNAL_ID_NAMESPACES", "WORK_KEY_PREFIXES",
                     "NO_WAL_FILESYSTEMS", "DatabaseError", "is_work_key",
                     "fts5_available", "fts5_trigram_available",
                     "compute_work_fingerprint", "schema_sql",
                     "_volume_filesystem", "_safe_journal_mode",
                     "_probe_process", "_win32_probe", "_posix_probe",
                     "_merge_bib", "_merge_external_ids",
                     "_find_work_by_external_ids", "_nullctx", "_now"):
            self.assertTrue(hasattr(database, name), name)
        for name in ("schema_sql", "_volume_filesystem", "_probe_process",
                     "_merge_bib", "_merge_external_ids", _NULLCTX_NAME):
            self.assertIs(getattr(database, name), getattr(db_helpers, name), name)

    def test_dismiss_job_items_source_keeps_the_forbidden_substrings_out(self):
        source = inspect.getsource(database.Database.dismiss_job_items)
        folded = source.casefold()
        for forbidden in ("delete", "update works", "update work_files",
                          "update files", "unlink", "rmtree"):
            self.assertNotIn(forbidden, folded)

    def test_volume_probe_patch_on_database_still_reaches_safe_journal_mode(self):
        with mock.patch.object(database, "_volume_filesystem", return_value="exFAT"):
            self.assertEqual(
                database._safe_journal_mode(Path("data/litman.sqlite3")), "DELETE")
        with mock.patch.object(database, "_volume_filesystem", return_value="NTFS"):
            self.assertEqual(
                database._safe_journal_mode(Path("data/litman.sqlite3")), "WAL")

    def test_probe_process_patch_on_database_reaches_own_process_probe(self):
        with mock.patch.object(database, "_probe_process",
                               return_value=(True, 123.5)):
            self.assertEqual(database._own_process_started_at(), 123.5)

    def test_dynamic_helper_wrappers_honour_database_patches(self):
        stamp = "2000-01-01T00:00:00Z"
        with mock.patch.object(database, "_now", return_value=stamp):
            self.assertEqual(db_works_mixin._now(), stamp)
            self.assertEqual(db_jobs_mixin._now(), stamp)

    def test_works_and_jobs_mixins_operate_on_a_temp_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "portable"
            db = database.Database(root)
            try:
                db.register_library("lib-a", "A", str(Path(tmp) / "lib"))
                work_id = db.upsert_work(
                    title="深度学习在教学设计中的应用研究",
                    first_author_family="张三", year=2023)
                self.assertIsInstance(work_id, int)
                self.assertEqual(len(db.list_libraries()), 1)
                job_id = db.create_job("lib-a", "DISCOVER")
                db.add_job_item(job_id, "doi:10.1/w49a", "openalex")
                db.dismiss_job_items(job_id=job_id, dismiss_all=True)
                states = {item["state"] for item in db.list_job_items(job_id)}
                self.assertEqual(states, {"SKIPPED"})
            finally:
                db.close()


_NULLCTX_NAME = "_nullctx"


# --------------------------------------------------------------------------- #
# 3. text_utils 收口
# --------------------------------------------------------------------------- #
class TextUtilsTests(unittest.TestCase):
    def test_has_cjk_is_shared_and_equivalent(self):
        samples = ["", None, "editing", "中", " gene 编辑 ", "ＡＢＣ"]
        for sample in samples:
            expected = text_utils.has_cjk(sample)
            for func in (metadata_guard.has_cjk, zh_pinyin.has_cjk,
                         cn_parser.has_cjk, identity.has_cjk):
                self.assertEqual(func(sample), expected, (func, sample))

    def test_title_similarity_variants_stay_exact(self):
        pairs = [
            ("Deep learning for protein structure prediction",
             "Deep learning for protein folding"),
            ("基于CRISPR的基因编辑技术研究", "CRISPR基因编辑技术"),
            ("", ""),
            ("Editorial", "Editorial"),
        ]
        for left, right in pairs:
            self.assertEqual(
                metadata_guard.title_similarity(left, right),
                text_utils.title_similarity(left, right), (left, right))
            self.assertEqual(
                identity.title_similarity(left, right),
                text_utils.word_title_similarity(left, right), (left, right))
            self.assertAlmostEqual(
                dofe_facade.title_similarity(left, right),
                DOFE_v6.title_similarity(left, right), 12, (left, right))
        self.assertIsNone(metadata_guard.title_similarity("", "Title"))
        self.assertEqual(identity.title_similarity("", "Title"), 0.0)

    def test_year_extraction_preserves_each_callers_boundaries(self):
        self.assertEqual(extract._year_of("(2020)"), 2020)
        self.assertIsNone(extract._year_of("2150"))
        self.assertIsNone(extract._year_of("1799"))
        self.assertEqual(cn_parser._year_of("发表于2024年第3期"), 2024)
        self.assertEqual(cn_parser._year_of("1600"), 1600)
        self.assertIsNone(cn_parser._year_of("not a year"))
        self.assertEqual(cn_sources._year_of({"year": "2024年第3期"}), 2024)
        self.assertEqual(cn_sources._year_of({"date": "2024-05"}), 2024)
        self.assertIsNone(cn_sources._year_of({}))
        self.assertEqual(cn_sources._year_of_text("1550 年"), 1550)
        self.assertEqual(zotero._year_of("2020-01-01"), 2020)
        self.assertIsNone(zotero._year_of("2150"))
        self.assertIsNone(zotero._year_of("1700"))
        self.assertEqual(archiver._year_of({"year": 2021}), 2021)
        self.assertEqual(
            archiver._year_of({"bib_json": json.dumps({"year": 2019})}), 2019)
        self.assertIsNone(archiver._year_of({"year": True}))
        self.assertIsNone(archiver._year_of({"year": "2020"}))
        self.assertIsNone(archiver._year_of({"bib_json": "not-json"}))

    def test_extract_year_core_handles_int_bool_and_bounds(self):
        self.assertEqual(text_utils.extract_year(2022), 2022)
        self.assertIsNone(text_utils.extract_year(True))
        self.assertIsNone(text_utils.extract_year(
            "2150", pattern=re.compile(r"(\d{4})"), group=1,
            min_year=1800, max_year=2100))
        self.assertEqual(text_utils.extract_year(
            "2150", pattern=re.compile(r"(\d{4})"), group=1), 2150)

    def test_utc_now_wrappers_share_one_format(self):
        pattern = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
        callers = (temp_workspace._now_iso, adopt._utc_now, enrich._utc_now,
                   adjudication._now_iso, checkpoint._now_iso,
                   text_utils.utc_now_iso)
        for function in callers:
            value = function()
            self.assertRegex(value, pattern, function)
            moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc)
            delta = abs((datetime.now(timezone.utc) - moment).total_seconds())
            self.assertLess(delta, 10, function)


# --------------------------------------------------------------------------- #
# 4. server/app.py 冷启动惰性导入
# --------------------------------------------------------------------------- #
class ServerAppLazyImportTests(unittest.TestCase):
    HEAVY = ("library_api", "pipeline_manager", "review_sources_api",
             "zotero_api", "stage3_bridge", "task_runner", "grobid_manager",
             "folder_picker", "skill_sync", "db_access")

    def test_heavy_server_modules_are_not_imported_at_module_scope(self):
        tree = ast.parse((SRC / "litman/server/app.py").read_text(encoding="utf-8"))
        top_imported = set()
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    top_imported.add(alias.name)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top_imported.add(alias.name.split(".")[0])
        for name in self.HEAVY:
            self.assertNotIn(name, top_imported, name)

    def test_importing_app_does_not_load_the_heavy_graph(self):
        code = (
            "import sys, litman.server.app\n"
            # ``db_access`` / ``skill_sync`` are tiny transitively-imported
            # helpers (http_utils / pty_manager); the heavy route & pipeline
            # graph must stay out of module import.
            "heavy = ['library_api', 'pipeline_manager', 'review_sources_api',"
            " 'zotero_api', 'stage3_bridge', 'task_runner', 'grobid_manager',"
            " 'folder_picker']\n"
            "loaded = [n for n in heavy if 'litman.server.' + n in sys.modules]\n"
            "print(','.join(loaded))\n"
        )
        env = dict(os.environ)
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(SRC) + (os.pathsep + existing if existing else "")
        proc = subprocess.run(
            [sys.executable, "-c", code], cwd=str(REPO), env=env,
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        loaded = [name for name in proc.stdout.strip().split(",") if name]
        self.assertEqual(loaded, [], "导入 app 时仍拉起了重模块: %s" % loaded)

    def test_public_contract_symbols_are_still_present(self):
        from litman.server import app as app_module
        from litman.server import http_utils

        self.assertIn("ui_theme", app_module.UI_SETTING_KEYS)
        self.assertEqual(app_module.MAX_REQUEST_BODY_BYTES, 64 * 1024 * 1024)
        self.assertIs(app_module._json, http_utils.json_response)
        self.assertIs(app_module._read_json, http_utils.read_json)
        self.assertIs(app_module._library_roots, http_utils.library_roots)
        self.assertTrue(callable(app_module.create_app))
        self.assertTrue(callable(app_module.start_server))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
