"""M2 temp workspace and legacy .part cleanup (A-17/18/19/20/21)."""

import os
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import tempfile
import time
import unittest

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman.acquisition.legacy_part_cleanup import cleanup_registered_parts  # noqa: E402
from litman.acquisition.temp_workspace import TempBudgetExceeded, TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402


def _age(path: Path, hours: float) -> None:
    stamp = time.time() - hours * 3600
    os.utime(path, (stamp, stamp))


def _age_slot(slot, hours: float) -> None:
    """Age a temp slot logically (meta.created_at) and physically (mtime)."""
    import json
    from datetime import datetime, timedelta, timezone
    stamp = datetime.now(timezone.utc) - timedelta(hours=hours)
    slot.meta["created_at"] = stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    slot.save_meta()
    _age(slot.path, hours)


class TempWorkspaceBudget(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "portable"
        self.paths = init_portable_root(self.root)
        self.paused = []

    def tearDown(self):
        self._tmp.cleanup()

    def _workspace(self, **overrides):
        config = replace(PortableConfig(), **overrides)
        return TempWorkspace(self.paths, config,
                             pause_callback=lambda reason: self.paused.append(reason))

    def test_slot_metadata_and_owner_tags(self):
        ws = self._workspace(temp_max_bytes=1024 * 1024)
        slot = ws.allocate(job_id=7, item_id=11, source="openalex", declared_size=100)
        self.assertTrue(slot.path.exists())
        meta = slot.meta
        self.assertEqual((meta["job_id"], meta["item_id"], meta["source"]), (7, 11, "openalex"))
        self.assertTrue(meta["active"])
        self.assertIn(meta["created_at"], slot.meta_path.read_text(encoding="utf-8"))

    def test_idle_files_removed_before_active(self):
        ws = self._workspace(temp_max_bytes=150)
        idle = ws.allocate(job_id=1, item_id=1, source="a")
        idle.path.write_bytes(b"x" * 100)
        ws.release(idle)
        _age_slot(idle, 24 * 8)
        active = ws.allocate(job_id=2, item_id=2, source="b")
        active.path.write_bytes(b"y" * 100)

        result = ws.enforce_budget()
        self.assertFalse(idle.path.exists(), "expired idle slot must go")
        self.assertTrue(active.path.exists(), "active slot must never be deleted")
        self.assertGreater(result["freed_bytes"], 0)

    def test_active_only_over_quota_pauses_then_cleans(self):
        ws = self._workspace(temp_max_bytes=100)
        active = ws.allocate(job_id=1, item_id=1, source="a")
        active.path.write_bytes(b"z" * 150)

        def release(_reason):
            self.paused.append(_reason)
            ws.release(active)

        ws.pause_callback = release
        result = ws.enforce_budget()
        self.assertTrue(self.paused, "pause callback must be invoked")
        self.assertTrue(result["paused"])
        self.assertFalse(active.path.exists())

    def test_single_file_over_budget_fails_fast(self):
        ws = self._workspace(temp_max_bytes=1000, temp_single_file_max_bytes=500)
        with self.assertRaises(TempBudgetExceeded) as caught:
            ws.allocate(job_id=1, item_id=1, source="a", declared_size=900)
        self.assertEqual(caught.exception.code, "TEMP_BUDGET_EXCEEDED")
        self.assertIn("temp_single_file_max_bytes", caught.exception.suggestion)

    def test_streaming_growth_is_capped(self):
        ws = self._workspace(temp_max_bytes=1000)
        with self.assertRaises(TempBudgetExceeded):
            ws.check_growth(900, 200)

    def test_clean_removes_old_idle_only(self):
        ws = self._workspace(temp_max_age_days=7)
        old = ws.allocate(job_id=1, item_id=1, source="a")
        old.path.write_bytes(b"a" * 10)
        ws.release(old)
        _age_slot(old, 24 * 8)
        fresh = ws.allocate(job_id=2, item_id=2, source="b")
        fresh.path.write_bytes(b"b" * 10)
        ws.release(fresh)

        report = ws.clean()
        self.assertFalse(old.path.exists())
        self.assertTrue(fresh.path.exists())
        self.assertGreater(report["freed_bytes"], 0)

    def test_status_reports_quota(self):
        ws = self._workspace(temp_max_bytes=4096)
        ws.allocate(job_id=1, item_id=1, source="a")
        status = ws.status()
        self.assertEqual(status["quota_bytes"], 4096)
        self.assertEqual(len(status["files"]), 1)
        self.assertEqual(status["files"][0]["job_id"], 1)


class LegacyPartCleanup(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.portable = base / "portable"
        init_portable_root(self.portable)
        self.library = base / "library"
        self.library.mkdir()
        self.outside = base / "outside"
        self.outside.mkdir()
        self.db = Database(self.portable)
        self.db.register_library("lib-a", "A", str(self.library))
        self.config = PortableConfig()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_old_parts_deleted_recent_kept(self):
        old = self.library / "book.pdf.part"
        old.write_bytes(b"old")
        recent = self.library / "chapter.part"
        recent.write_bytes(b"new")
        keep = self.library / "book.pdf"
        keep.write_bytes(b"%PDF")
        _age(old, 30)
        _age(recent, 1)

        report = cleanup_registered_parts(self.db, self.config)
        self.assertFalse(old.exists(), "stale .part must be removed")
        self.assertTrue(recent.exists(), "recent .part must survive")
        self.assertTrue(keep.exists(), ".pdf must never be touched")
        self.assertEqual(report["libraries_scanned"], 1)
        self.assertEqual(len(report["deleted"]), 1)

    def test_unregistered_directory_is_ignored(self):
        stray = self.outside / "keep.part"
        stray.write_bytes(b"x")
        _age(stray, 48)
        report = cleanup_registered_parts(self.db, self.config)
        self.assertTrue(stray.exists())
        self.assertEqual(report["deleted"], [])

    def test_reparse_escape_is_skipped(self):
        import subprocess

        target = self.outside / "escape.part"
        target.write_bytes(b"x")
        _age(target, 48)
        link_dir = self.library / "linked"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link_dir), str(self.outside)],
                              capture_output=True)
        if made.returncode != 0:
            detail = (made.stderr or made.stdout or b"").decode("utf-8", "replace")
            self.skipTest("cannot create a junction here: %s" % detail)

        report = cleanup_registered_parts(self.db, self.config)
        self.assertTrue(target.exists(), "a file reached through a junction must survive")
        codes = {row["code"] for row in report["skipped"]}
        self.assertIn("E_SKIP_REPARSE_POINT", codes)

    def test_permission_error_is_recorded_not_raised(self):
        blocked = self.library / "locked.part"
        blocked.write_bytes(b"x")
        _age(blocked, 48)
        os.chmod(blocked, 0o444)
        try:
            report = cleanup_registered_parts(self.db, self.config)
        finally:
            os.chmod(blocked, 0o666)
        if report["deleted"]:
            self.skipTest("filesystem allowed deleting a read-only file")
        self.assertTrue(report["failed"])
        self.assertIn(report["failed"][0]["code"],
                      {"E_SKIP_SHARING_VIOLATION", "E_SKIP_PERMISSION", "E_SKIP_OS_ERROR"})

    def test_missing_library_root_reported(self):
        self.db.register_library("lib-b", "B", str(self.library / "gone"))
        report = cleanup_registered_parts(self.db, self.config)
        self.assertEqual(report["libraries_scanned"], 1)
        self.assertTrue(report["libraries_missing"])


if __name__ == "__main__":
    unittest.main()
