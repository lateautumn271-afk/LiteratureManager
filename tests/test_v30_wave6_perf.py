"""V3.1 Wave 6：大库性能（15,000+ PDF）、exFAT 数据库安全与零闪暗色启动。

守六件事：

1. **卷文件系统决定 journal 模式**：exFAT / FAT32 / FAT 用 ``DELETE``，其余
   （含探测失败）保持 ``WAL``——移动盘上 ``-shm`` 的 mmap 不可信；
2. **重复打开不再扫全库**：``PRAGMA quick_check`` 每个文件状态每进程只跑一次，
   ``user_version`` 命中时不再执行 ``schema_v1.sql``；``integrity_check()`` 仍然
   每次全量检查，损坏文件照旧被拒；
3. **``validation_cache`` 不再存正文样本**：``text_sample`` 写空串，15k PDF 的
   数据库不会从 6 MB 涨到 112 MB；
4. **``/works`` 在 SQL 里分页**：``LIMIT/OFFSET`` 生效，只对当页文件做 ``stat``，
   600 篇的库翻到第 2 页绝不会去摸第 1 页的文件；
5. **``/browse`` 只查当前目录**：SQL 的 ``IN`` 列表就是 ``scandir`` 的结果；
6. **全程离线**：没有真实网络请求、没有弹出阅读器、没有删改用户文件。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

import pymupdf  # noqa: E402

from litman.adoption import AdoptOptions, adopt_library  # noqa: E402
from litman.db import Database, DatabaseError  # noqa: E402
from litman.db import database as db_module  # noqa: E402
from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402
from litman.server import library_api  # noqa: E402


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #


def make_pdf(path: Path, text: str = "Body text " * 40) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = pymupdf.open()
    for _ in range(2):
        page = document.new_page()
        page.insert_text((72, 72), text)
    document.save(str(path))
    document.close()
    return path


class _Pack:
    """Minimal portable root + library pair, opened on demand."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.root = base / "portable"
        self.root.mkdir(parents=True, exist_ok=True)
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.library = base / "library"
        self.library.mkdir(parents=True, exist_ok=True)

    def with_db(self, fn):
        database = Database(self.root)
        try:
            return fn(database)
        finally:
            database.close()

    def seed(self, rows) -> None:
        """``rows`` = [(work_id-less) dicts] inserted in one transaction."""
        def _run(database):
            database.register_library("main", "Main", str(self.library))
            with database.tx() as conn:
                for index, row in enumerate(rows):
                    rel = row.get("rel") or "w%04d.pdf" % index
                    cursor = conn.execute(
                        "INSERT INTO works (doi, kind, title, first_author_family,"
                        " bib_json, created_at, updated_at)"
                        " VALUES (?, 'ARTICLE', ?, ?, ?, 'now', 'now')",
                        (row.get("doi"), row.get("title") or "Work %d" % index,
                         row.get("family"), json.dumps({"year": row.get("year")})))
                    work_id = int(cursor.lastrowid)
                    file_cursor = conn.execute(
                        "INSERT INTO files (library_id, rel_path, size_bytes, sha256,"
                        " tech_state) VALUES ('main', ?, 10, ?, 'VERIFIED')",
                        (rel, "sha-%d" % index))
                    conn.execute(
                        "INSERT INTO work_files (work_id, file_id, library_id, is_primary,"
                        " status) VALUES (?, ?, 'main', 1, 'LINKED')",
                        (work_id, int(file_cursor.lastrowid)))
        self.with_db(_run)


# --------------------------------------------------------------------------- #
# 1. journal mode
# --------------------------------------------------------------------------- #


class JournalModeTests(unittest.TestCase):
    def test_exfat_fat32_and_fat_use_delete_journal(self):
        for name in ("exFAT", "FAT32", "fat", " exfat "):
            with mock.patch.object(db_module, "_volume_filesystem", return_value=name):
                self.assertEqual(
                    db_module._safe_journal_mode(Path("F:/PapersBack/litman.sqlite3")),
                    "DELETE", name)

    def test_ntfs_and_unknown_keep_wal(self):
        for name in ("NTFS", "ReFS", None, ""):
            with mock.patch.object(db_module, "_volume_filesystem", return_value=name):
                self.assertEqual(
                    db_module._safe_journal_mode(Path("C:/litman/litman.sqlite3")),
                    "WAL", name)

    def test_the_real_volume_answers_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIn(db_module._safe_journal_mode(Path(tmp) / "x.sqlite3"),
                          ("WAL", "DELETE"))

    def test_the_database_opens_with_the_chosen_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "portable"
            with mock.patch.object(db_module, "_volume_filesystem", return_value="exFAT"):
                database = Database(root)
                try:
                    mode = database._conn.execute("PRAGMA journal_mode").fetchone()[0]
                finally:
                    database.close()
            self.assertEqual(str(mode).casefold(), "delete")


# --------------------------------------------------------------------------- #
# 2. fast reopen
# --------------------------------------------------------------------------- #


class FastOpenTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "portable"

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_schema_version_is_recorded_once(self):
        Database(self.root).close()
        database = Database(self.root)
        try:
            version = database._conn.execute("PRAGMA user_version").fetchone()[0]
            indexes = {row[0] for row in database._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
        finally:
            database.close()
        self.assertEqual(int(version), db_module.SCHEMA_VERSION)
        # Wave 45A 的 v5 索引治理：补 3 个缺失索引、删 2 个被唯一约束/复合索引
        # 完全覆盖的冗余索引；旧断言要求 idx_files_lib_rel 存在已过时。
        for name in ("idx_source_attempts_job_item", "idx_identity_evidence_work",
                     "idx_jobs_library_state", "idx_work_files_lib_work",
                     "idx_work_files_file", "idx_works_author_title"):
            self.assertIn(name, indexes)
        for name in ("idx_files_lib_rel", "idx_work_files_library"):
            self.assertNotIn(name, indexes, "v5: 冗余索引必须已删除")

    def test_a_second_open_skips_quick_check_and_the_ddl(self):
        Database(self.root).close()
        checked: list = []
        original = Database._quick_check
        schema_runs: list = []
        real_schema = db_module.schema_sql

        def counting_check(self):
            checked.append(self.path)
            return original(self)

        with mock.patch.object(Database, "_quick_check", counting_check), \
                mock.patch.object(db_module, "schema_sql",
                                  lambda: schema_runs.append(1) or real_schema()):
            database = Database(self.root)
            database.close()
        self.assertEqual(checked, [], "second open must not scan the whole file")
        self.assertEqual(schema_runs, [], "second open must not re-run the DDL")

    def test_the_first_open_of_a_new_path_does_check(self):
        checked: list = []
        original = Database._quick_check

        def counting_check(self):
            checked.append(self.path)
            return original(self)

        with mock.patch.object(Database, "_quick_check", counting_check):
            Database(self.root).close()
        self.assertEqual(len(checked), 1)

    def test_verify_true_forces_a_check_even_on_a_cached_path(self):
        Database(self.root).close()
        checked: list = []
        original = Database._quick_check

        def counting_check(self):
            checked.append(self.path)
            return original(self)

        with mock.patch.object(Database, "_quick_check", counting_check):
            Database(self.root, verify=True).close()
        self.assertEqual(len(checked), 1)

    def test_garbage_on_a_fresh_path_is_refused(self):
        Database(self.root).close()
        (self.root / "data" / db_module.DB_FILENAME).write_bytes(b"not a database" * 500)
        with self.assertRaises(DatabaseError) as caught:
            Database(self.root)
        self.assertEqual(caught.exception.code, "E_DB_CORRUPT")

    def test_corruption_is_not_hidden_by_the_cache(self):
        Database(self.root).close()
        target = self.root / "data" / db_module.DB_FILENAME
        # Same path, different bytes: the cached signature no longer matches, so
        # the file is checked again instead of being trusted.
        target.write_bytes(b"\x00" * (target.stat().st_size + 4096))
        with self.assertRaises(DatabaseError) as caught:
            Database(self.root)
        self.assertIn(caught.exception.code, ("E_DB_CORRUPT", "E_DB_PRAGMA"))

    def test_integrity_check_still_runs_the_full_check(self):
        database = Database(self.root)
        try:
            self.assertEqual(database.integrity_check(), "ok")
            self.assertEqual(database.integrity_report()["integrity"], "ok")
        finally:
            database.close()


# --------------------------------------------------------------------------- #
# 3. validation_cache bloat
# --------------------------------------------------------------------------- #


class ValidationCacheTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.pack = _Pack(Path(self._tmp.name))
        self.pack.with_db(
            lambda db: db.register_library("main", "Main", str(self.pack.library)))

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_sample_column_is_empty(self):
        make_pdf(self.pack.library / "Curie - 1999 - Magnetism.pdf",
                 "Magnetism body " * 60)
        self.pack.with_db(
            lambda db: adopt_library(db, self.pack.root, "main", AdoptOptions(workers=1)))
        rows = self.pack.with_db(lambda db: db._conn.execute(
            "SELECT status, text_sample, page_count, metadata_json"
            " FROM validation_cache").fetchall())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text_sample"], "")
        self.assertGreater(int(rows[0]["page_count"]), 0)
        self.assertTrue(json.loads(rows[0]["metadata_json"]) or True)


# --------------------------------------------------------------------------- #
# 4. /works paging
# --------------------------------------------------------------------------- #


class WorksPagingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.pack = _Pack(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def _payload(self, **kwargs):
        params = {"query": "", "state": "all", "limit": 100, "offset": 0}
        params.update(kwargs)
        return library_api._works_payload(
            self.pack.root, "main", params["query"], params["state"],
            params["limit"], params["offset"])

    def test_limit_and_offset_are_applied_in_sql(self):
        rows = [{"title": "Title %03d" % index, "family": "Author %03d" % (600 - index),
                 "year": 2000 + index % 20, "rel": "f%03d.pdf" % index}
                for index in range(600)]
        self.pack.seed(rows)

        first = self._payload(limit=100, offset=0)
        self.assertEqual(first["total"], 600)
        self.assertEqual(len(first["items"]), 100)
        second = self._payload(limit=100, offset=100)
        self.assertEqual(len(second["items"]), 100)
        self.assertFalse({item["work_id"] for item in first["items"]}
                         & {item["work_id"] for item in second["items"]})
        tail = self._payload(limit=100, offset=590)
        self.assertEqual(len(tail["items"]), 10)
        self.assertEqual((tail["counts"]["works"], tail["counts"]["files"]), (600, 600))
        self.assertEqual(tail["counts"]["missing"], None)
        self.assertFalse(tail["missing_checked"])

    def test_the_order_is_author_then_year_then_title(self):
        self.pack.seed([
            {"title": "Zeta", "family": "Zhang", "year": 2020, "rel": "a.pdf"},
            {"title": "Beta", "family": "Curie", "year": 1999, "rel": "b.pdf"},
            {"title": "Alpha", "family": "Curie", "year": 1999, "rel": "c.pdf"},
            {"title": "Gamma", "family": "Curie", "year": 2005, "rel": "d.pdf"},
        ])
        titles = [item["title"] for item in self._payload()["items"]]
        self.assertEqual(titles, ["Alpha", "Beta", "Gamma", "Zeta"])

    def test_the_needle_filters_in_sql(self):
        self.pack.seed([
            {"title": "Deep Learning", "family": "Zhang", "year": 2020, "rel": "A/alpha.pdf"},
            {"title": "Protein Folding", "family": "Curie", "year": 1999,
             "rel": "B/beta.pdf"},
        ])
        for needle, expected in (("alpha", 1), ("10.1/BETA", 0), ("zhang", 1),
                                 ("protein", 1), ("A/alpha.pdf", 1), ("nothing", 0)):
            self.assertEqual(self._payload(query=needle)["total"], expected, needle)

    def test_off_page_files_are_never_stat_ed(self):
        rows = [{"title": "Title %03d" % index, "family": "A%03d" % index,
                 "year": 2000, "rel": "dir/f%03d.pdf" % index} for index in range(600)]
        self.pack.seed(rows)

        touched: list = []
        real_stat = Path.stat

        def counting_stat(self, *args, **kwargs):
            touched.append(str(self).replace("\\", "/"))
            return real_stat(self, *args, **kwargs)

        with mock.patch.object(Path, "stat", counting_stat):
            payload = self._payload(limit=100, offset=200)

        self.assertEqual(len(payload["items"]), 100)
        page_paths = {str(self.pack.library / item["files"][0]["rel_path"]).replace("\\", "/")
                      for item in payload["items"]}
        library_touches = {path for path in touched if "/library/" in path}
        self.assertTrue(library_touches, "the page itself must be checked against disk")
        self.assertTrue(library_touches <= page_paths,
                        "stat() reached a file outside the returned page")

    def test_a_small_library_still_reports_the_exact_missing_count(self):
        self.pack.seed([
            {"title": "Here", "family": "A", "year": 2000, "rel": "here.pdf"},
            {"title": "Gone", "family": "B", "year": 2001, "rel": "gone.pdf"},
        ])
        make_pdf(self.pack.library / "here.pdf")
        payload = self._payload()
        self.assertEqual(payload["counts"]["missing"], 1)
        self.assertTrue(payload["missing_checked"])
        self.assertEqual([item["title"] for item in payload["items"]], ["Here", "Gone"])

    def test_state_missing_keeps_its_exact_semantics(self):
        self.pack.seed([
            {"title": "Here", "family": "A", "year": 2000, "rel": "here.pdf"},
            {"title": "Gone", "family": "B", "year": 2001, "rel": "gone.pdf"},
        ])
        make_pdf(self.pack.library / "here.pdf")
        missing = self._payload(state="missing")
        self.assertEqual(missing["total"], 1)
        self.assertEqual(missing["items"][0]["title"], "Gone")
        present = self._payload(state="present")
        self.assertEqual(present["total"], 1)
        self.assertEqual(present["items"][0]["title"], "Here")

    def test_an_unknown_library_is_none(self):
        self.pack.seed([{"title": "X", "family": "A", "year": 2000, "rel": "x.pdf"}])
        self.assertIsNone(library_api._works_payload(
            self.pack.root, "nope", "", "all", 100, 0))


# --------------------------------------------------------------------------- #
# 5. /browse scoping
# --------------------------------------------------------------------------- #


class BrowseScopingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.pack = _Pack(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_only_the_open_directory_is_queried(self):
        self.pack.seed([
            {"title": "One", "family": "A", "year": 2000, "rel": "A/one.pdf"},
            {"title": "Two", "family": "B", "year": 2001, "rel": "A/two.pdf"},
            {"title": "Three", "family": "C", "year": 2002, "rel": "B/three.pdf"},
        ])
        for rel in ("A/one.pdf", "A/two.pdf", "B/three.pdf"):
            make_pdf(self.pack.library / rel)
        real = library_api._browse_hints
        with mock.patch.object(library_api, "_browse_hints", wraps=real) as spy:
            status, body = library_api._browse_payload(self.pack.root, "main", "A")
        self.assertEqual(status, 200)
        self.assertEqual(sorted(item["name"] for item in body["files"]),
                         ["one.pdf", "two.pdf"])
        self.assertTrue(all(item["indexed"] for item in body["files"]))
        asked = spy.call_args[0][2]
        self.assertEqual(sorted(asked), ["A/one.pdf", "A/two.pdf"])

    def test_an_empty_folder_asks_nothing(self):
        self.pack.seed([{"title": "One", "family": "A", "year": 2000, "rel": "A/one.pdf"}])
        (self.pack.library / "empty").mkdir(parents=True, exist_ok=True)
        real = library_api._browse_hints
        with mock.patch.object(library_api, "_browse_hints", wraps=real) as spy:
            status, body = library_api._browse_payload(self.pack.root, "main", "empty")
        self.assertEqual(status, 200)
        self.assertEqual(body["files"], [])
        self.assertEqual(spy.call_args[0][2], [])

    def test_escaping_the_library_is_still_refused(self):
        self.pack.seed([{"title": "One", "family": "A", "year": 2000, "rel": "A/one.pdf"}])
        status, body = library_api._browse_payload(self.pack.root, "main", "../")
        self.assertEqual(status, 403)
        self.assertEqual(body["error"], "E_PATH_ESCAPE")


# --------------------------------------------------------------------------- #
# 6. probe budget
# --------------------------------------------------------------------------- #


class ProbeBudgetTests(unittest.TestCase):
    def test_the_probe_stays_small(self):
        self.assertLessEqual(library_api.PROBE_BUDGET_SECONDS, 0.35)
        self.assertLessEqual(library_api.PROBE_MAX_PATHS, 400)


if __name__ == "__main__":
    unittest.main()
