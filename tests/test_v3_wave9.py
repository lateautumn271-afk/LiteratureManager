"""V3.1 Wave 9: no-op organize skips, visible apply feedback, adopt/UI coexistence.

Three live-testing wounds on the 15,084-PDF library:

1. ``plan_organize`` emitted a MOVE onto the file's own path for every file that
   was already in place — 15k actions, 15k full-file hashes, and an approval
   dialog nobody could meaningfully review.
2. ``/apply`` failures were only reported behind the modal overlay, and success
   was a 4-second top-bar toast; the user had no way to tell whether their click
   did anything.
3. An adopt scan set the Stage-2 flag, so every read returned
   ``stage-2 batch is running`` (a lie), the works table blanked, and the top bar
   reset to ``0 文献 · 0 文件``.

Everything here is offline: the GROBID probe is irrelevant, the adopt thread runs
a fake ``run_adoption``, and HTTP goes through a real ``start_server`` on a
loopback port with a temp portable root.
"""

import asyncio
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))
from tests.ui_source import read_page_source  # noqa: E402

from tests.style_source import read_stylesheet  # noqa: E402
# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402

from aiohttp import ClientSession  # noqa: E402

from litman.archive.planner import plan_organize  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402
from litman.server import db_access  # noqa: E402
from litman.validation.pdf_tech import sha256_of  # noqa: E402

UI = SOURCE / "ui" / "src"


# --------------------------------------------------------------------------- #
# Fix 1 — plan_organize never emits a MOVE onto itself
# --------------------------------------------------------------------------- #


class OrganizeSkipTests(unittest.TestCase):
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

    # -- helpers -----------------------------------------------------------

    def _write(self, rel_path: str, payload: bytes = b"%PDF-1.4 fake\n") -> Path:
        path = self.lib / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def _register(self, path: Path, *, title="Title", author="Zhang", year=2020,
                  doi="10.1234/alpha"):
        rel = str(path.relative_to(self.lib)).replace(os.sep, "/")
        work = self.db.upsert_work(doi=doi, title=title,
                                   first_author_family=author, year=year)
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=rel,
                                      size_bytes=path.stat().st_size,
                                      sha256=sha256_of(path))
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)

    def _canonical(self, filename="Zhang - 2020 - Title.pdf") -> str:
        return "Zh/" + filename

    # -- the bug -----------------------------------------------------------

    def test_already_organized_files_are_skipped_before_hashing(self):
        for index in range(3):
            path = self._write(self._canonical("Zhang - 2020 - Title %d.pdf" % index))
            # Unique DOIs: upsert_work keys on the DOI, so a shared one would
            # merge the three titles into the first work.
            self._register(path, title="Title %d" % index,
                           doi="10.1234/alpha-%d" % index)
        with mock.patch("litman.archive.planner.sha256_of",
                        side_effect=AssertionError("hash must not run for a no-op")) as hashed:
            plan = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["summary"]["skipped_unchanged"], 3)
        self.assertEqual(plan["review_required"], [])
        hashed.assert_not_called()

    def test_a_real_move_is_still_emitted_and_hashed(self):
        loose = self._write("loose.pdf")
        self._register(loose)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        action = plan["actions"][0]
        self.assertEqual(action["op_type"], "MOVE")
        self.assertTrue(action["target_path"].endswith("Zh" + os.sep + "Zhang - 2020 - Title.pdf")
                        or action["target_path"].endswith("Zh/Zhang - 2020 - Title.pdf"))
        self.assertEqual(plan["summary"]["skipped_unchanged"], 0)
        self.assertEqual(action["expected_source_sha256"], sha256_of(loose))

    def test_a_different_filename_is_still_emitted(self):
        # A genuinely different name is not the canonical one, so it must move.
        variant = self._write(self._canonical("Zhang - 2020 - Title (preprint).pdf"))
        self._register(variant)
        with mock.patch("litman.archive.planner.sha256_of", return_value="0" * 64):
            plan = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual(len(plan["actions"]), 1)
        self.assertEqual(plan["summary"]["skipped_unchanged"], 0)

    @unittest.skipUnless(os.name == "nt", "case collapsing is a Windows behaviour")
    def test_a_case_only_filename_difference_is_a_no_op(self):
        # Wave 9.1: ``build_plan`` resolves both sides, and Windows collapses
        # case, so a case-only rename would emit ``source_path == target_path``.
        # It is skipped instead of being shown as an action that does nothing.
        variant = self._write(self._canonical("zhang - 2020 - Title.pdf"))
        self._register(variant)
        plan = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["summary"]["skipped_unchanged"], 1)

    @unittest.skipUnless(os.name == "nt", "case collapsing is a Windows behaviour")
    def test_all_caps_author_in_an_existing_mixed_case_folder_is_a_no_op(self):
        # The live case: the folder on disk is ``Al/`` but the surname is
        # ALL-CAPS, so ``classify_directory("ALBERTI")`` returns ``AL``. The
        # relative paths differ, yet resolve() — which build_plan applies to
        # both sides — points at the very same file. 15 such plans reached the
        # approval dialog on F:\PapersBack\Ecology.
        path = self._write("Al/ALBERTI - 2019 - Title.pdf")
        self._register(path, title="Title", author="ALBERTI", year=2019,
                       doi="10.1234/alberti")
        plan = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual([a for a in plan["actions"]
                          if a["source_path"] == a["target_path"]], [])
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["summary"]["skipped_unchanged"], 1)
        self.assertEqual(plan["summary"]["total"], 0)
        self.assertEqual(plan["review_required"], [])

    def test_unregistered_files_stay_in_review_not_in_skipped(self):
        self._write(self._canonical())
        plan = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual(plan["summary"]["skipped_unchanged"], 0)
        self.assertEqual([item["reason"] for item in plan["review_required"]],
                         ["E_NOT_REGISTERED"])

    def test_summary_keeps_its_existing_keys(self):
        loose = self._write("loose.pdf")
        self._register(loose)
        plan = plan_organize(self.db, "lib-a")
        for key in ("total", "by_type", "bytes"):
            self.assertIn(key, plan["summary"])
        self.assertEqual(plan["summary"]["total"], 1)
        self.assertEqual(plan["plan_sha256"], plan["plan_sha256"].lower())
        self.assertEqual(len(plan["plan_sha256"]), 64)


# --------------------------------------------------------------------------- #
# Fix 3 — two independent busy flags, read-only browsing during adopt
# --------------------------------------------------------------------------- #


class BusyFlagTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self):
        db_access.set_adopt_busy(False)
        db_access.set_stage2_busy(False)

    def test_flags_are_independent(self):
        self.assertFalse(db_access.any_batch_busy())
        db_access.set_adopt_busy(True)
        self.assertTrue(db_access.adopt_busy())
        self.assertFalse(db_access.stage2_busy())
        self.assertTrue(db_access.any_batch_busy())
        db_access.set_adopt_busy(False)
        db_access.set_stage2_busy(True)
        self.assertTrue(db_access.stage2_busy())
        self.assertFalse(db_access.adopt_busy())
        db_access.set_stage2_busy(False)
        self.assertFalse(db_access.any_batch_busy())

    def test_short_db_names_the_real_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = init_portable_root(Path(tmp) / "portable")
            Database(paths.root).close()
            db_access.set_adopt_busy(True)
            with self.assertRaises(Exception) as caught:
                with db_access.short_db(paths.root):
                    pass
            self.assertEqual(caught.exception.code, "E_DB_LOCKED")
            self.assertEqual(caught.exception.detail, "adoption scan is running")
            db_access.set_adopt_busy(False)
            db_access.set_stage2_busy(True)
            with self.assertRaises(Exception) as caught:
                with db_access.short_db(paths.root):
                    pass
            self.assertEqual(caught.exception.detail, "stage-2 batch is running")

    def test_readonly_handle_refuses_writes_and_takes_no_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = init_portable_root(Path(tmp) / "portable")
            database = Database(paths.root)
            database.register_library("lib-a", "A", tmp)
            database.close()
            db_access.set_adopt_busy(True)
            with db_access.short_readonly_db(paths.root) as readonly:
                self.assertEqual(readonly.list_libraries()[0]["id"], "lib-a")
                self.assertFalse(db_access.lock_path(paths.root).exists(),
                                 "read-only browsing must not take the portable lock")
                with self.assertRaises(sqlite3.OperationalError):
                    readonly._conn.execute("DELETE FROM libraries")
            self.assertFalse(db_access.lock_path(paths.root).exists())

    async def test_adopt_manager_sets_adopt_busy_not_stage2(self):
        from litman.server.library_api import AdoptManager

        seen = {}
        done = threading.Event()

        def fake_run(database, portable_root, library_id, **kwargs):
            seen["adopt"] = db_access.adopt_busy()
            seen["stage2"] = db_access.stage2_busy()
            done.set()
            return {"adopted": 0, "skipped": 0, "with_doi": 0, "without_doi": 0,
                    "enriched": 0, "resolved_dois": 0, "corrupt": 0, "single_page": 0,
                    "updated": 0, "report_path": None, "cancelled": False}

        with tempfile.TemporaryDirectory() as tmp:
            paths = init_portable_root(Path(tmp) / "portable")
            Database(paths.root).close()
            manager = AdoptManager()
            with mock.patch("litman.adoption.run_adoption", side_effect=fake_run):
                self.assertTrue(manager.start(paths.root, "lib-a", enrich_bib=False,
                                              resolve_doi=False, enrich_only=False,
                                              workers=1))
                for _ in range(200):
                    if done.is_set() and not manager.busy():
                        break
                    await asyncio.sleep(0.01)
            self.assertEqual(seen, {"adopt": True, "stage2": False})
            self.assertFalse(db_access.adopt_busy())
            self.assertFalse(db_access.stage2_busy())

    async def test_pipeline_refuses_to_start_during_adopt(self):
        from litman.server.pipeline_manager import PipelineBusy, PipelineManager

        with tempfile.TemporaryDirectory() as tmp:
            paths = init_portable_root(Path(tmp) / "portable")
            Database(paths.root).close()
            manager = PipelineManager(paths.root)
            db_access.set_adopt_busy(True)
            try:
                with self.assertRaises(PipelineBusy):
                    manager.start("lib-a", [])
            finally:
                db_access.set_adopt_busy(False)
                manager.shutdown(timeout=1.0)


# --------------------------------------------------------------------------- #
# Fix 3 — HTTP: reads keep working, writes still refuse
# --------------------------------------------------------------------------- #


class _Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.lib = base / "lib-a"
        self.lib.mkdir()
        self.payload = self.lib / "loose.pdf"
        self.payload.write_bytes(b"%PDF-1.4 wave9\n")

        database = Database(self.paths.root)
        database.register_library("lib-a", "A", str(self.lib))
        work = database.upsert_work(doi="10.1234/alpha", title="Title",
                                    first_author_family="Zhang", year=2020)
        file_id = database.upsert_file(library_id="lib-a", rel_path="loose.pdf",
                                       size_bytes=self.payload.stat().st_size,
                                       sha256=sha256_of(self.payload))
        database.link_work_file(work, file_id, "lib-a", is_primary=True)
        database.close()

        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.opened: list = []

        from litman.server.app import start_server

        self.handle = await start_server(self.root, self.web, opener=self.opened.append)
        self.base_url = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        db_access.set_adopt_busy(False)
        db_access.set_stage2_busy(False)
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    def headers(self) -> dict:
        return {"X-Litman-Token": self.token}

    async def call(self, method: str, path: str, *, json_body=None):
        async with self.session.request(method, self.base_url + path, json=json_body,
                                        headers=self.headers(),
                                        allow_redirects=False) as response:
            return response.status, await response.json()


class ReadOnlyDuringAdoptTests(_Case):
    async def test_reads_return_real_data_while_adopt_runs(self):
        db_access.set_adopt_busy(True)

        status, overview = await self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        self.assertTrue(overview["ok"])
        self.assertEqual(overview["libraries"], 1)
        self.assertEqual(overview["works"], 1)

        status, libraries = await self.call("GET", "/api/libraries")
        self.assertEqual(status, 200, libraries)
        self.assertEqual([item["id"] for item in libraries["libraries"]], ["lib-a"])

        status, works = await self.call("GET", "/api/libraries/lib-a/works")
        self.assertEqual(status, 200, works)
        self.assertEqual(works["total"], 1)
        self.assertEqual(works["items"][0]["doi"], "10.1234/alpha")

        status, browse = await self.call("GET", "/api/libraries/lib-a/browse")
        self.assertEqual(status, 200, browse)
        self.assertEqual([item["name"] for item in browse["files"]], ["loose.pdf"])

    async def test_writes_refuse_with_the_honest_message(self):
        db_access.set_adopt_busy(True)

        status, body = await self.call("POST", "/api/libraries",
                                       json_body={"name": "B", "path": str(self.lib)})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_DB_LOCKED")
        self.assertEqual(body["detail"], "adoption scan is running")

        status, body = await self.call("POST", "/api/libraries/lib-a/adopt", json_body={})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_ADOPT_BUSY")

    async def test_apply_refuses_while_adopt_runs(self):
        status, plan = await self.call("POST", "/api/libraries/lib-a/plan",
                                       json_body={"kind": "organize"})
        self.assertEqual(status, 200, plan)
        db_access.set_adopt_busy(True)
        status, body = await self.call("POST", "/api/libraries/lib-a/apply", json_body={
            "plan_sha256": plan["plan_sha256"], "confirm_summary": "审查过"})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_DB_LOCKED")
        self.assertEqual(body["detail"], "adoption scan is running")

    async def test_stage2_still_degrades_reads(self):
        # The historical contract: a download batch owns the lock and the UI
        # streams progress over the socket, so a read fails fast instead of
        # silently serving a half-written snapshot.
        db_access.set_stage2_busy(True)
        status, overview = await self.call("GET", "/api/overview")
        self.assertEqual(status, 200, overview)
        self.assertFalse(overview["ok"])
        self.assertEqual(overview["error"], "E_DB_LOCKED")
        self.assertEqual(overview["detail"], "stage-2 batch is running")


# --------------------------------------------------------------------------- #
# Fix 1/2/3 — UI contracts
# --------------------------------------------------------------------------- #


class UiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.inspector = (UI / "components" / "PlanInspector.tsx").read_text(encoding="utf-8")
        cls.library = read_page_source(UI / "pages" / "LibraryPage.tsx")
        cls.app = (UI / "App.tsx").read_text(encoding="utf-8")
        cls.types = read_types(UI / "types.ts")
        cls.css = read_stylesheet(UI / "styles" / "app.css")

    def test_plan_summary_carries_skipped_unchanged(self):
        self.assertIn("skipped_unchanged?: number", self.types)
        self.assertIn("已跳过无变化", self.inspector)
        self.assertIn("summary.skipped_unchanged", self.inspector)

    def test_inspector_renders_the_apply_error_inside_the_dialog(self):
        self.assertIn("error?: string", self.inspector)
        self.assertIn("modal-error", self.inspector)
        self.assertIn(".modal-error", self.css)

    def test_inspector_all_chip_counts_once(self):
        # Wave 9 also fixed ``全部 444 444``: the label must not embed the count.
        self.assertIn('name === "ALL" ? t("全部")', self.inspector)
        self.assertNotIn('t("全部 {n}", { n: total })', self.inspector)

    def test_library_page_tracks_apply_result_and_error(self):
        self.assertIn("setApplyResult", self.library)
        self.assertIn("apply-done", self.library)
        self.assertIn(".apply-done", self.css)
        self.assertIn("{kind}动作已完成 · 共执行 {n} 项", self.library)
        self.assertIn("error={applyError}", self.library)
        self.assertIn("全部 {n} 个文件已按规范归位，无需移动", self.library)
        self.assertIn("已归位 {n}", self.library)

    def test_load_works_never_wipes_the_same_library(self):
        self.assertIn("prev && prev.library.id === libId ? prev : null", self.library)
        self.assertIn('t("入库扫描正在进行，稍等一下再试")', self.library)

    def test_library_page_restores_a_running_adopt_on_mount(self):
        self.assertIn('"/api/libraries/adopt/status"', self.library)
        self.assertIn("setAdoptStatus(payload)", self.library)
        self.assertIn("setAdoptOpen(true)", self.library)

    def test_overview_only_accepts_a_valid_snapshot(self):
        self.assertIn("if (payload && payload.ok) setOverview(payload);", self.app)


class I18nAuditTests(unittest.TestCase):
    def test_every_cjk_key_has_an_english_entry_and_no_duplicates(self):
        cjk = re.compile(r"[\u4e00-\u9fff]")
        used = set()
        files = []
        for base, dirs, names in os.walk(UI):
            dirs[:] = [d for d in dirs if d != "node_modules"]
            for name in names:
                if name.endswith((".tsx", ".ts")):
                    files.append(Path(base) / name)
        pattern = re.compile(r"""\bt\(\s*"((?:[^"\\]|\\.)*)"\s*[,)]""")
        for path in files:
            if path.name == "en.ts":
                continue
            for match in pattern.finditer(path.read_text(encoding="utf-8")):
                if cjk.search(match.group(1)):
                    used.add(match.group(1))
        source = (UI / "i18n" / "en.ts").read_text(encoding="utf-8")
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', source, re.MULTILINE)
        missing = sorted(key for key in used if key not in set(keys))
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(missing, [])
        self.assertEqual(duplicates, [])
        self.assertGreater(len(keys), 600)


if __name__ == "__main__":
    unittest.main()
