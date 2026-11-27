"""M5A: planner boundary fixes, legacy migration, sanitised export, docs drill."""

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
from litman.archive import apply_plan, archive_verified, plan_dedup  # noqa: E402
from litman.archive.planner import plan_organize  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.migration import migrate_legacy  # noqa: E402
from litman.portable import PortableConfig, init_portable_root, write_settings  # noqa: E402
from litman.reporting import export_doi_lists, export_job_report  # noqa: E402
from litman.validation import WorkTarget, validate_candidate  # noqa: E402
from litman.validation.pdf_tech import sha256_of  # noqa: E402

FAKE_SECRET = "FAKE_KEY_DO_NOT_LEAK_999"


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
        self.library = self.base / "lib"
        self.library.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.library))

    def tearDown(self):
        if getattr(self, "db", None) is not None:
            self.db.close()
        self._tmp.cleanup()


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class PlannerBoundaryFixes(Base):
    """M4 defects closed: no invented author, MOVE keeps files.rel_path honest."""

    def test_unregistered_pdf_goes_to_review_not_actions(self):
        make_pdf(self.library / "loose.pdf", ["doi:10.1234/alpha", "Zhang", "2020"])
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["review_required"][0]["reason"], "E_NOT_REGISTERED")

    def test_missing_author_is_reviewed_not_invented(self):
        page = make_pdf(self.library / "no-author.pdf", ["doi:10.1234/beta", "2020", "Untitled"])
        work_id = self.db.upsert_work(doi="10.1234/beta", title="Untitled", year=2020,
                                      first_author_family=None)
        file_id = self.db.upsert_file(library_id="lib-a", rel_path="no-author.pdf",
                                      size_bytes=page.stat().st_size, sha256=sha256_of(page))
        self.db.link_work_file(work_id, file_id, "lib-a", is_primary=True)

        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(plan["actions"], [])
        reasons = {row["reason"] for row in plan["review_required"]}
        self.assertIn("E_AUTHOR_MISSING", reasons)
        blob = json.dumps(plan, ensure_ascii=False)
        self.assertNotIn("Unknown", blob)
        self.assertNotIn("Un/", blob)

    def test_move_updates_files_rel_path(self):
        page = make_pdf(self.library / "moves.pdf", ["doi:10.1234/gamma", "Zhang", "2020"])
        work_id = self.db.upsert_work(doi="10.1234/gamma", title="Moves", year=2020,
                                      first_author_family="Zhang")
        file_id = self.db.upsert_file(library_id="lib-a", rel_path="moves.pdf",
                                      size_bytes=page.stat().st_size, sha256=sha256_of(page))
        self.db.link_work_file(work_id, file_id, "lib-a", is_primary=True)

        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        approval = self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "organize")
        apply_plan(self.db, plan, approval["approval_id"])

        expected = Path(plan["actions"][0]["target_path"]).relative_to(self.library)
        expected_rel = str(expected).replace(os.sep, "/")
        rows = self.db._conn.execute("SELECT rel_path FROM files").fetchall()
        self.assertEqual(rows[0]["rel_path"], expected_rel)
        self.assertTrue(Path(plan["actions"][0]["target_path"]).is_file())


class LegacyMigration(Base):
    """A-02 / A-03 / A-22"""

    def test_missing_pdf_is_listed_for_fetch(self):
        txt = self.base / "old.txt"
        txt.write_text("10.1234/never-seen\n", encoding="utf-8")
        report = migrate_legacy(self.db, None, library_id="lib-a", doi_txt=txt)
        self.assertEqual(report["doi"]["imported"], 1)
        self.assertEqual(report["doi"]["missing_pdf_need_fetch"], ["10.1234/never-seen"])
        status = self.db._conn.execute("SELECT status FROM legacy_imports").fetchone()["status"]
        self.assertEqual(status, "LEGACY_UNVERIFIED")

    def test_relocated_file_found_by_hash(self):
        target = WorkTarget(doi="10.1234/alpha", title="Alpha", first_author_family="Zhang",
                            year=2020)
        page = make_pdf(self.base / "incoming.pdf",
                        ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])
        outcome = validate_candidate(page, target)
        self.assertEqual(outcome.decision, "VERIFIED")
        archived = archive_verified(self.db, page, outcome, target, "lib-a")

        # Simulate a move done outside the app: DB still points at the old path.
        old = self.library / archived["rel_path"]
        moved = self.library / "Zh" / "moved-by-user.pdf"
        old.rename(moved)
        self.assertFalse(old.exists())

        txt = self.base / "old.txt"
        txt.write_text("10.1234/alpha\n", encoding="utf-8")
        report = migrate_legacy(self.db, None, library_id="lib-a", doi_txt=txt)
        self.assertEqual(report["doi"]["relocated_by_hash"], ["10.1234/alpha"])
        rows = self.db._conn.execute("SELECT rel_path FROM files").fetchall()
        self.assertEqual(rows[0]["rel_path"], "Zh/moved-by-user.pdf")

    def test_config_secrets_never_persisted(self):
        config = self.base / "scihub-config.json"
        payload = {
            "naming_mode": "author_year_title",
            "custom_template": "{author} - {year} - {title}.pdf",
            "concurrency": 4,
            "retries": 2,
            "core_api_key": FAKE_SECRET,
            "unpaywall_email": FAKE_SECRET + "@example.invalid",
            "crossref_mailto": FAKE_SECRET + "@example.invalid",
        }
        config.write_text(json.dumps(payload), encoding="utf-8")
        write_settings(self.paths, PortableConfig())
        before = hashlib.sha256(config.read_bytes()).hexdigest()

        report = migrate_legacy(self.db, None, library_id="lib-a", scihub_config=config)
        after = hashlib.sha256(config.read_bytes()).hexdigest()
        self.assertEqual(before, after, "legacy source must not be modified")

        self.assertEqual(report["config"]["scihub"]["naming_mode"], "author_year_title")
        fields = {row["field"] for row in report["credentials_to_configure_via_env"]}
        self.assertIn("core_api_key", fields)
        self.assertEqual(report["source_files_modified"], False)

        blob = json.dumps(report, ensure_ascii=False)
        self.assertNotIn(FAKE_SECRET, blob, "secret leaked into the report")

        dump = "\n".join(str(tuple(row)) for row in self.db._conn.execute(
            "SELECT * FROM legacy_imports").fetchall())
        self.assertNotIn(FAKE_SECRET, dump)

        settings = self.paths.settings
        self.assertNotIn(FAKE_SECRET, settings.read_text(encoding="utf-8"))


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class ExportGate(Base):
    """Only a真 archived SUCCESS reaches success_dois.txt."""

    def _job_with_states(self):
        job = self.db.create_job("lib-a", "ACQUIRE")
        downloaded = self.db.add_job_item(job, "10.1234/downloaded")
        verified = self.db.add_job_item(job, "10.1234/verified")
        success_doi = "10.1234/alpha"
        success = self.db.add_job_item(job, success_doi)

        self.db.update_item_stage(downloaded, "DOWNLOADED", state="DOWNLOADED")
        self.db.update_item_stage(verified, "VERIFIED", state="VERIFIED")

        target = WorkTarget(doi=success_doi, title="Alpha", first_author_family="Zhang",
                            year=2020)
        page = make_pdf(self.base / "ok.pdf",
                        ["doi:%s" % success_doi, "Zhang Wei", "2020", "Body"])
        outcome = validate_candidate(page, target)
        archive_verified(self.db, page, outcome, target, "lib-a", job_item_id=success)
        return job, downloaded, verified, success

    def test_downloaded_and_verified_never_succeed(self):
        job, *_ = self._job_with_states()
        target_dir = self.base / "reports"
        result = export_doi_lists(self.db, job, target_dir)
        success_text = (target_dir / "success_dois.txt").read_text(encoding="utf-8")
        self.assertEqual(success_text.strip(), "10.1234/alpha")
        review_text = (target_dir / "review_dois.txt").read_text(encoding="utf-8")
        self.assertIn("10.1234/downloaded", review_text)
        self.assertIn("10.1234/verified", review_text)
        self.assertEqual(result["lists"]["success_dois.txt"]["count"], 1)

    def test_csv_and_json_are_stable_and_sanitised(self):
        job, *_ = self._job_with_states()
        csv_path = self.base / "report.csv"
        json_path = self.base / "report.json"
        export_job_report(self.db, job, fmt="csv", output_path=csv_path)
        export_job_report(self.db, job, fmt="json", output_path=json_path)

        header = csv_path.read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(header, "doi,library_id,stage,state,source,error_code,archived_rel_path")
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        self.assertEqual(list(payload["items"][0].keys()),
                         ["doi", "library_id", "stage", "state", "source", "error_code",
                          "archived_rel_path"])
        self.assertNotIn(FAKE_SECRET, json_path.read_text(encoding="utf-8"))


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class ZeroBackgroundDrill(Base):
    """A-31: a new user touches only the shipped samples and an empty portable root."""

    def test_init_to_export_with_samples_only(self):
        docs = SOURCE / "docs"
        samples = docs / "examples" / "sample_dois.txt"
        self.assertTrue(samples.is_file())
        self.assertTrue((docs / "快速开始.md").is_file())
        self.assertTrue((docs / "配置与维护.md").is_file())
        self.assertTrue((docs / "ACCEPTANCE_MATRIX_A01_A32.md").is_file())

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "fresh-portable"
            library = Path(tmp) / "books"
            library.mkdir()

            def run(argv):
                stream = io.StringIO()
                with contextlib.redirect_stdout(stream):
                    code = cli.main(argv)
                return code, json.loads(stream.getvalue())

            code, out = run(["init", "--portable-root", str(root), "--json"])
            self.assertEqual(code, 0, out)
            code, out = run(["library", "add", "--portable-root", str(root),
                             "--name", "main", "--path", str(library), "--json"])
            self.assertEqual(code, 0, out)
            code, out = run(["intake", "--input", str(samples), "--library", "main", "--json"])
            self.assertEqual(code, 0, out)
            self.assertGreaterEqual(out["pending"], 1)

            pdf = make_pdf(Path(tmp) / "manual.pdf",
                           ["doi:10.1234/example.alpha", "Example Author", "2021", "Body"])
            code, out = run(["manual-import", "--portable-root", str(root), "--library", "main",
                             "--file", str(pdf), "--doi", "10.1234/example.alpha",
                             "--title", "Example Alpha", "--author", "Example", "--year", "2021",
                             "--json"])
            self.assertEqual(code, 0, out)

            db = Database(root)
            try:
                job = db.create_job("main", "ACQUIRE")
                db.add_job_item(job, "10.1234/example.alpha")
            finally:
                db.close()

            code, out = run(["export", "--portable-root", str(root), "--job", str(job),
                             "--format", "json", "--output", str(Path(tmp) / "r.json"),
                             "--json"])
            self.assertEqual(code, 0, out)

        for name in ("快速开始.md", "配置与维护.md", "ACCEPTANCE_MATRIX_A01_A32.md",
                     "examples/sample_settings.json", "examples/sample_dois.txt"):
            text = (docs / name).read_text(encoding="utf-8")
            self.assertNotIn(FAKE_SECRET, text)
            self.assertNotIn("sk-", text)


if __name__ == "__main__":
    unittest.main()
