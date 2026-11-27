"""M4 archive closure: replace, naming, dedup, cross-library copy, recovery, approvals."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from litman import cli  # noqa: E402
from litman.archive import (  # noqa: E402
    ArchiveError, apply_plan, archive_verified, copy_verified_across_libraries,
    import_manual_pdf, plan_dedup, reconcile_incomplete_operations, replace_corrupted_pdf,
)
from litman.archive import naming as naming_mod  # noqa: E402
from litman.archive.planner import build_plan, compute_plan_sha256, plan_organize  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import init_portable_root  # noqa: E402
from litman.validation import WorkTarget, validate_candidate  # noqa: E402
from litman.validation.pdf_tech import sha256_of  # noqa: E402


def make_pdf(path: Path, lines) -> Path:
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 18
    doc.save(str(path))
    doc.close()
    return path


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib_a = self.base / "lib-a"
        self.lib_b = self.base / "lib-b"
        self.lib_a.mkdir()
        self.lib_b.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib_a))
        self.db.register_library("lib-b", "B", str(self.lib_b))

    def tearDown(self):
        if getattr(self, "db", None) is not None:
            self.db.close()
        self._tmp.cleanup()

    def good_pdf(self, name="good.pdf", doi="10.1234/alpha", author="Zhang", year=2020):
        path = self.base / name
        return make_pdf(path, ["doi:%s" % doi, "%s Wei" % author, str(year), "Body text."])

    def verified(self, path, target):
        outcome = validate_candidate(path, target)
        self.assertEqual(outcome.decision, "VERIFIED", outcome.as_dict())
        return outcome


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class AtomicReplace(Base):
    """A-09 / A-10"""

    def _setup_old(self):
        target = WorkTarget(doi="10.1234/alpha", title="Alpha", first_author_family="Zhang",
                            year=2020)
        old = self.lib_a / "Broken - 2020 - Alpha.pdf"
        old.write_bytes(b"%PDF-1.4\nbroken body\n%%EOF\n")
        old_sha = sha256_of(old)
        incoming = self.lib_a / "_incoming"
        incoming.mkdir(exist_ok=True)
        candidate = make_pdf(incoming / "new.pdf",
                            ["doi:10.1234/alpha", "Zhang Wei", "2020", "Replacement body."])
        plan = build_plan(self.db, "lib-a", "replace", [{
            "op_type": "REPLACE", "source_path": str(candidate), "target_path": str(old),
            "expected_source_sha256": sha256_of(candidate),
            "expected_target_sha256": old_sha, "work_doi": "10.1234/alpha"}])
        approval = self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "replace one")
        return target, old, candidate, plan, approval["approval_id"]

    def test_replace_succeeds_and_keeps_no_backup(self):
        target, old, candidate, plan, approval_id = self._setup_old()
        result = replace_corrupted_pdf(self.db, candidate, target, "lib-a", old.name,
                                       plan=plan, approval_id=approval_id)
        self.assertFalse(result["old_backup_kept"])
        self.assertEqual(sha256_of(old), result["sha256"])
        self.assertEqual(len(list(self.lib_a.glob("*.pdf"))), 1, "no legacy copy may survive")
        row = self.db.upsert_file  # presence check only
        files = self.db._conn.execute("SELECT sha256 FROM files").fetchall()
        self.assertEqual(files[0]["sha256"], result["sha256"])

    def test_drift_refused(self):
        target, old, candidate, plan, approval_id = self._setup_old()
        with open(old, "ab") as stream:
            stream.write(b"X")
        with self.assertRaises(ArchiveError) as caught:
            replace_corrupted_pdf(self.db, candidate, target, "lib-a", old.name,
                                  plan=plan, approval_id=approval_id)
        self.assertEqual(caught.exception.code, "E_TARGET_DRIFT")


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class NamingAndCollision(Base):
    """A-11"""

    def test_two_works_with_same_name_coexist(self):
        first = WorkTarget(doi="10.1234/alpha", title="Same Title",
                           first_author_family="Zhang", year=2020)
        second = WorkTarget(doi="10.1234/beta", title="Same Title",
                            first_author_family="Zhang", year=2020)
        p1 = make_pdf(self.base / "a.pdf", ["doi:10.1234/alpha", "Zhang", "2020", "Same Title"])
        p2 = make_pdf(self.base / "b.pdf", ["doi:10.1234/beta", "Zhang", "2020", "Same Title"])

        r1 = archive_verified(self.db, p1, self.verified(p1, first), first, "lib-a")
        r2 = archive_verified(self.db, p2, self.verified(p2, second), second, "lib-a")
        self.assertNotEqual(r1["rel_path"], r2["rel_path"])
        self.assertTrue((self.lib_a / r1["rel_path"]).is_file())
        self.assertTrue((self.lib_a / r2["rel_path"]).is_file())
        self.assertIn("doi-", r2["rel_path"])

    def test_missing_author_is_refused(self):
        target = WorkTarget(doi="10.1234/gamma", title="No Author", year=2020)
        page = make_pdf(self.base / "c.pdf", ["doi:10.1234/gamma", "2020", "No Author"])
        outcome = self.verified(page, target)
        with self.assertRaises(ArchiveError) as caught:
            archive_verified(self.db, page, outcome, target, "lib-a")
        self.assertEqual(caught.exception.code, "E_AUTHOR_MISSING")

    def test_classification_uses_author_field(self):
        self.assertEqual(naming_mod.classify_directory("Zhang Wei"), "Zh")
        self.assertEqual(naming_mod.classify_directory("Öberg"), "Ob")


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class Dedup(Base):
    """A-12 / A-13 / A-14"""

    def _seed(self, target, filename, body_lines=None):
        page = make_pdf(self.base / filename, body_lines or ["doi:10.1234/alpha", "Zhang", "2020"])
        outcome = self.verified(page, target)
        return archive_verified(self.db, page, outcome, target, "lib-a")

    def test_identical_copies_dedup_after_approval(self):
        target = WorkTarget(doi="10.1234/alpha", title="Alpha", first_author_family="Zhang",
                            year=2020)
        first = self._seed(target, "one.pdf")
        copy_path = self.lib_a / "Zh" / "manual-copy.pdf"
        copy_path.write_bytes((self.lib_a / first["rel_path"]).read_bytes())
        work_id = first["work_id"]
        file_id = self.db.upsert_file(library_id="lib-a", rel_path="Zh/manual-copy.pdf",
                                      size_bytes=copy_path.stat().st_size,
                                      sha256=sha256_of(copy_path))
        self.db.link_work_file(work_id, file_id, "lib-a", is_primary=False)

        plan = plan_dedup(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        approval = self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "dedup")
        apply_plan(self.db, plan, approval["approval_id"])
        self.assertFalse(copy_path.exists(), "non-primary duplicate removed")
        self.assertTrue((self.lib_a / first["rel_path"]).is_file(), "primary must survive")

    def test_different_bytes_never_deleted(self):
        target = WorkTarget(doi="10.1234/alpha", title="Alpha", first_author_family="Zhang",
                            year=2020)
        first = self._seed(target, "one.pdf")
        other = self.lib_a / "Zh" / "other.pdf"
        make_pdf(other, ["doi:10.1234/alpha", "Zhang", "2020", "A different rendering"])
        file_id = self.db.upsert_file(library_id="lib-a", rel_path="Zh/other.pdf",
                                      size_bytes=other.stat().st_size, sha256=sha256_of(other))
        self.db.link_work_file(first["work_id"], file_id, "lib-a", is_primary=False)

        plan = plan_dedup(self.db, "lib-a")
        self.assertEqual(plan["actions"], [])
        self.assertTrue(plan["review_required"])
        self.assertEqual(plan["review_required"][0]["reason"], "CONFLICT_DIFFERENT_BYTES")
        self.assertTrue(other.is_file())

    def test_cross_library_copy_leaves_source(self):
        target = WorkTarget(doi="10.1234/alpha", title="Alpha", first_author_family="Zhang",
                            year=2020)
        first = self._seed(target, "one.pdf")
        source_path = self.lib_a / first["rel_path"]
        before = (sha256_of(source_path), source_path.stat().st_mtime_ns)

        result = copy_verified_across_libraries(self.db, "10.1234/alpha", "lib-a", "lib-b", target)
        after = (sha256_of(source_path), source_path.stat().st_mtime_ns)
        self.assertEqual(before, after, "source library must not change")

        links = self.db.list_work_files(library_id="lib-b")
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["work_id"], first["work_id"], "one work, two links")
        self.assertEqual(len(self.db.list_work_files(work_id=first["work_id"])), 2)
        self.assertTrue((self.lib_b / result["rel_path"]).is_file())


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class FailureAndRecovery(Base):
    """A-15 / A-23"""

    def test_naming_failure_keeps_verified(self):
        job = self.db.create_job("lib-a", "ACQUIRE")
        item = self.db.add_job_item(job, "10.1234/alpha")
        self.db.update_item_stage(item, "VERIFIED", state="VERIFIED")

        target = WorkTarget(doi="10.1234/alpha", title="No Author", year=2020)
        page = make_pdf(self.base / "x.pdf", ["doi:10.1234/alpha", "2020", "No Author"])
        outcome = self.verified(page, target)
        with self.assertRaises(ArchiveError):
            archive_verified(self.db, page, outcome, target, "lib-a", job_item_id=item)

        state = self.db.list_job_items(job)[0]["state"]
        self.assertEqual(state, "VERIFIED")
        self.assertNotEqual(state, "SUCCESS")

    def test_reconcile_commits_when_disk_matches(self):
        done = self.lib_a / "Zh" / "done.pdf"
        done.parent.mkdir(parents=True)
        done.write_bytes(b"%PDF-1.4 done")
        sha = sha256_of(done)
        op_id = self.db.prepare_file_operation("MOVE", "lib-a", str(done), source_sha256=sha)
        report = reconcile_incomplete_operations(self.db)
        self.assertEqual(report["committed"], [op_id])
        self.assertEqual(self.db.find_incomplete_operations(), [])

    def test_reconcile_escalates_on_mismatch(self):
        wrong = self.lib_a / "Zh" / "wrong.pdf"
        wrong.parent.mkdir(parents=True)
        wrong.write_bytes(b"%PDF-1.4 actual")
        op_id = self.db.prepare_file_operation("MOVE", "lib-a", str(wrong),
                                               source_sha256="0" * 64)
        report = reconcile_incomplete_operations(self.db)
        self.assertEqual(report["needs_reconciliation"][0]["op_id"], op_id)
        status = [row for row in self.db._conn.execute(
            "SELECT status FROM file_operations WHERE op_id = ?", (op_id,))][0]["status"]
        self.assertEqual(status, "NEEDS_RECONCILIATION")


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class PlansAndApprovals(Base):
    """A-24 / A-25 / A-26 + CLI end to end"""

    def _register(self, path: Path, doi="10.1234/alpha", author="Zhang"):
        rel = str(path.relative_to(self.lib_a)).replace(os.sep, "/")
        work = self.db.upsert_work(doi=doi, title=path.stem, first_author_family=author,
                                   year=2020)
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=rel,
                                      size_bytes=path.stat().st_size, sha256=sha256_of(path))
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)

    def _loose_pdf(self, name="loose.pdf"):
        path = self.lib_a / name
        make_pdf(path, ["doi:10.1234/alpha", "Zhang", "2020", "Loose paper"])
        self._register(path)
        return path

    def test_organize_only_touches_root_by_default(self):
        self._loose_pdf()
        classified = self.lib_a / "Zh" / "already.pdf"
        classified.parent.mkdir(parents=True)
        make_pdf(classified, ["doi:10.1234/beta", "Zhang", "2020"])
        self._register(classified, doi="10.1234/beta")

        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        self.assertEqual(Path(plan["actions"][0]["source_path"]).name, "loose.pdf")

        deep = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual(len(deep["actions"]), 2)

    def test_apply_requires_valid_approval(self):
        self._loose_pdf()
        plan = plan_organize(self.db, "lib-a")

        with self.assertRaises(Exception) as missing:
            apply_plan(self.db, plan, "")
        self.assertIn(getattr(missing.exception, "code", ""), {"E_APPROVAL_REQUIRED", "E_APPROVAL_UNKNOWN"})

        approval = self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "organize")
        tampered = dict(plan)
        tampered["actions"] = list(plan["actions"])
        tampered["kind"] = "something-else"
        with self.assertRaises(Exception) as caught:
            apply_plan(self.db, tampered, approval["approval_id"])
        self.assertEqual(getattr(caught.exception, "code", ""), "E_PLAN_TAMPERED")

        cross = self.db.record_plan_approval(plan["plan_sha256"], "lib-b", "cross")
        with self.assertRaises(Exception) as wrong_lib:
            apply_plan(self.db, plan, cross["approval_id"])
        self.assertEqual(getattr(wrong_lib.exception, "code", ""), "E_APPROVAL_LIBRARY_MISMATCH")

        apply_plan(self.db, plan, approval["approval_id"])
        with self.assertRaises(Exception) as reused:
            apply_plan(self.db, plan, approval["approval_id"])
        self.assertEqual(getattr(reused.exception, "code", ""), "E_APPROVAL_CONSUMED")

    def test_cli_plan_approve_apply_and_manual_import(self):
        self._loose_pdf()
        self.db.close()  # the CLI owns its own connection; release the lock first
        self.db = None
        plan_file = self.base / "plan.json"

        def run(argv):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                code = cli.main(argv)
            return code, json.loads(stream.getvalue())

        root = str(self.paths.root)
        code, out = run(["plan", "--portable-root", root, "--library", "lib-a",
                         "--kind", "organize", "--output", str(plan_file), "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(out["actions"], 1)

        code, out = run(["approve", "--portable-root", root, "--plan", str(plan_file), "--json"])
        self.assertEqual(code, 0, out)
        approval_id = out["approval_id"]

        code, out = run(["apply", "--portable-root", root, "--plan", str(plan_file),
                         "--approval", approval_id, "--json"])
        self.assertEqual(code, 0, out)

        code, out = run(["apply", "--portable-root", root, "--plan", str(plan_file),
                         "--approval", "bogus", "--json"])
        self.assertEqual(code, 3)

        manual = make_pdf(self.base / "manual.pdf",
                          ["doi:10.1234/beta", "Li", "2021", "Manual paper"])
        code, out = run(["manual-import", "--portable-root", root, "--library", "lib-a",
                         "--file", str(manual), "--doi", "10.1234/beta", "--title", "Manual paper",
                         "--author", "Li", "--year", "2021", "--json"])
        self.assertEqual(code, 0, out)

        code, out = run(["reconcile", "--portable-root", root, "--json"])
        self.assertEqual(code, 0, out)
        self.assertIn("committed", out)
        self.db = Database(self.paths.root)


if __name__ == "__main__":
    unittest.main()
