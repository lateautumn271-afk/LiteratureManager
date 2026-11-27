"""M1B product DB: embedded store schema, 12-table v1 schema, approvals, recovery, backup."""

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman import cli  # noqa: E402
from litman.db import Database, DatabaseError  # noqa: E402
from litman.portable import init_portable_root  # noqa: E402

CORE_TABLES = {
    "libraries", "works", "files", "work_files", "jobs", "job_items",
    "source_attempts", "identity_evidence", "file_operations", "approvals",
    "legacy_imports", "backups",
}


class StoreSchemaEmbedded(unittest.TestCase):
    def test_schema_loads_and_creates_real_tables(self):
        from litman.store import connect, create_schema, schema_sql

        self.assertGreater(len(schema_sql()), 10_000, "embedded schema must be the real one")
        with tempfile.TemporaryDirectory() as tmp:
            conn = connect(str(Path(tmp) / "store.db"))
            try:
                pragmas = create_schema(conn)
                tables = {row[0] for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertEqual(pragmas["journal_mode"], "wal")
                self.assertTrue({"import_batch", "import_event", "task", "evidence"} <= tables)
            finally:
                conn.close()

    def test_single_transaction_task_flow(self):
        from litman.store import connect, create_schema, tx

        with tempfile.TemporaryDirectory() as tmp:
            conn = connect(str(Path(tmp) / "store.db"))
            try:
                create_schema(conn)
                with tx(conn):
                    conn.execute(
                        "INSERT INTO import_batch (batch_id, source_path, queue_sha256,"
                        " queue_schema, authoritative, imported_at)"
                        " VALUES ('b1','queue.json', ?, 'lm.queue.v1', 0, '2026-01-01T00:00:00Z')",
                        ("c" * 64,))
                    conn.execute(
                        "INSERT INTO doi_identity (doi_key, first_seen_item_id,"
                        " first_seen_batch_id, created_at)"
                        " VALUES ('10.1234/alpha','item-1','b1','2026-01-01T00:00:00Z')")
                    conn.execute(
                        "INSERT INTO task (doi_key, state, origin_batch_id, created_at, updated_at)"
                        " VALUES ('10.1234/alpha','QUEUED','b1','2026-01-01T00:00:00Z',"
                        "'2026-01-01T00:00:00Z')")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM task").fetchone()[0], 1)

                # A failure inside the block must leave no trace at all.
                with self.assertRaises(RuntimeError):
                    with tx(conn):
                        conn.execute(
                            "INSERT INTO doi_identity (doi_key, first_seen_item_id,"
                            " first_seen_batch_id, created_at)"
                            " VALUES ('10.1234/beta','item-2','b1','2026-01-01T00:00:00Z')")
                        conn.execute(
                            "INSERT INTO task (doi_key, state, origin_batch_id, created_at,"
                            " updated_at) VALUES ('10.1234/beta','QUEUED','b1',"
                            "'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')")
                        raise RuntimeError("boom")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM task").fetchone()[0], 1)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM doi_identity").fetchone()[0], 1)

                # The frozen schema refuses unlogged state transitions by trigger.
                import sqlite3 as _sqlite3
                with self.assertRaises(_sqlite3.IntegrityError):
                    conn.execute("UPDATE task SET state='CLAIMED', claimed_by='worker-1'")
            finally:
                conn.close()


class ProductSchema(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        init_portable_root(self.root)
        self.db = Database(self.root)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_twelve_tables_and_integrity(self):
        report = self.db.integrity_report()
        self.assertEqual(report["integrity"], "ok")
        self.assertEqual(set(report["tables"]) & CORE_TABLES, CORE_TABLES)
        self.assertGreaterEqual(report["tables_count"], 12)

    def test_library_register_and_relocate(self):
        self.db.register_library("lib-a", "A", "D:/books")
        self.assertEqual(self.db.list_libraries()[0]["root_path"], "D:/books")
        self.db.relocate_library("lib-a", "E:/moved/books")
        self.assertEqual(self.db.list_libraries()[0]["root_path"], "E:/moved/books")
        with self.assertRaises(DatabaseError) as caught:
            self.db.relocate_library("missing", "X:/nope")
        self.assertEqual(caught.exception.code, "E_LIBRARY_MISSING")

    def test_job_states_persist_and_success_is_gated(self):
        self.db.register_library("lib-a", "A", "D:/books")
        job = self.db.create_job("lib-a", "ACQUIRE")
        item = self.db.add_job_item(job, "10.1234/alpha", "openalex")
        self.db.update_item_stage(item, "DOWNLOADED", state="DOWNLOADED")

        with self.assertRaises(DatabaseError) as caught:
            self.db.update_item_stage(item, "DONE", state="SUCCESS")
        self.assertEqual(caught.exception.code, "E_STAGE_SKIP")

        self.db.update_item_stage(item, "VERIFIED", state="VERIFIED")
        self.db.update_item_stage(item, "DONE", state="SUCCESS", verified=True)
        summary = self.db.get_job_summary(job)
        self.assertEqual(summary["by_state"]["SUCCESS"], 1)
        self.assertEqual(summary["verified_archived"], "NOT_CHECKED")

    def test_approval_one_shot_and_fail_closed(self):
        self.db.register_library("lib-a", "A", "D:/books")
        self.db.register_library("lib-b", "B", "D:/other")
        plan = "a" * 64
        approval = self.db.record_plan_approval(plan, "lib-a", "rename 3 files")

        self.assertTrue(self.db.verify_and_consume_approval(
            approval["approval_id"], plan, "lib-a")["consumed"])

        cases = [
            ("E_APPROVAL_CONSUMED", approval["approval_id"], plan, "lib-a"),
            ("E_APPROVAL_UNKNOWN", "no-such-approval", plan, "lib-a"),
        ]
        for code, approval_id, digest, library in cases:
            with self.assertRaises(DatabaseError) as caught:
                self.db.verify_and_consume_approval(approval_id, digest, library)
            self.assertEqual(caught.exception.code, code)

        wrong_digest = self.db.record_plan_approval(plan, "lib-a", "digest attempt")
        with self.assertRaises(DatabaseError) as caught:
            self.db.verify_and_consume_approval(wrong_digest["approval_id"], "b" * 64, "lib-a")
        self.assertEqual(caught.exception.code, "E_APPROVAL_PLAN_MISMATCH")

        cross = self.db.record_plan_approval(plan, "lib-a", "cross library attempt")
        with self.assertRaises(DatabaseError) as caught:
            self.db.verify_and_consume_approval(cross["approval_id"], plan, "lib-b")
        self.assertEqual(caught.exception.code, "E_APPROVAL_LIBRARY_MISMATCH")

        # The API refuses to mint an already-expired approval (schema CHECK), so a
        # genuinely stale row is seeded the way history would leave one behind:
        # created and expired in the past, still satisfying expires_at > created_at.
        self.db._conn.execute(
            "INSERT INTO approvals (approval_id, plan_sha256, library_id, action_summary,"
            " created_at, expires_at) VALUES ('old-approval', ?, 'lib-a', 'stale',"
            " '2019-01-01T00:00:00Z', '2019-01-01T00:01:00Z')", (plan,))
        with self.assertRaises(DatabaseError) as caught:
            self.db.verify_and_consume_approval("old-approval", plan, "lib-a")
        self.assertEqual(caught.exception.code, "E_APPROVAL_EXPIRED")

    def test_prepared_operation_survives_restart(self):
        self.db.register_library("lib-a", "A", "D:/books")
        op_id = self.db.prepare_file_operation("MOVE", "lib-a", "D:/books/x.pdf",
                                               source_sha256="b" * 64)
        self.db.close()  # simulate a crash: no commit

        reopened = Database(self.root)
        try:
            pending = reopened.find_incomplete_operations()
            self.assertEqual([row["op_id"] for row in pending], [op_id])
            self.assertEqual(pending[0]["status"], "PREPARED")
            reopened.commit_file_operation(op_id)
            self.assertEqual(reopened.find_incomplete_operations(), [])
        finally:
            reopened.close()
            self.db = Database(self.root)

    def test_backup_and_rotation(self):
        self.db.register_library("lib-a", "A", "D:/books")
        first = self.db.backup_database(max_count=2)
        self.assertTrue(Path(first["path"]).is_file())
        self.assertGreater(first["size_bytes"], 0)

        for _ in range(3):
            self.db.backup_database(max_count=2)
        remaining = sorted((self.root / "backups").glob("litman-*.sqlite3"))
        self.assertLessEqual(len(remaining), 2, [p.name for p in remaining])

    def test_second_instance_is_refused(self):
        with self.assertRaises(DatabaseError) as caught:
            Database(self.root)
        self.assertEqual(caught.exception.code, "E_DB_LOCKED")


class ProductCli(unittest.TestCase):
    def _run(self, argv):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(argv)
        return code, json.loads(stream.getvalue())

    def test_cli_library_and_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "portable"
            library = Path(tmp) / "books"
            library.mkdir()
            self._run(["init", "--portable-root", str(root), "--json"])

            code, out = self._run(["library", "add", "--portable-root", str(root),
                                   "--name", "main", "--path", str(library), "--json"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["files_touched"], 0)

            code, out = self._run(["library", "list", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["count"], 1)

            code, out = self._run(["db", "integrity", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["integrity"], "ok")

            code, out = self._run(["db", "backup", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0, out)
            self.assertTrue(Path(out["path"]).is_file())

    def test_cli_library_rejects_missing_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "portable"
            code, out = self._run(["library", "add", "--portable-root", str(root),
                                   "--name", "x", "--path", str(Path(tmp) / "nope"), "--json"])
            self.assertEqual(code, 3)
            self.assertEqual(out["error"], "E_LIBRARY_PATH")


if __name__ == "__main__":
    unittest.main()
