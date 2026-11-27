"""M3 dual validation: technical gate, identity gate, cache, DB and CLI (A-04..A-08).

Every PDF is generated in a temporary directory and deleted with it; nothing is
committed to the repository.
"""

import contextlib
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
except ImportError:  # pragma: no cover - the pdf extra is required for this suite
    pymupdf = None

from litman import cli  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import init_portable_root  # noqa: E402
from litman.validation import VALIDATOR_VERSION, WorkTarget, validate_candidate  # noqa: E402
from litman.validation.pdf_tech import PyMuPdfBackend, validate_pdf_technical  # noqa: E402


def make_pdf(path: Path, lines, *, pages: int = 1, image_only: bool = False) -> Path:
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page()
        if image_only:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 64, 64), 0)
            pix.clear_with(80)
            page.insert_image(pymupdf.Rect(50, 50, 400, 400), pixmap=pix)
        else:
            y = 72
            for line in lines:
                page.insert_text((72, y), line, fontsize=12)
                y += 18
    doc.save(str(path))
    doc.close()
    return path


def make_broken(path: Path) -> Path:
    path.write_bytes(b"%PDF-1.4\nthis stream is not a pdf body\n%%EOF\n")
    return path


def make_empty(path: Path) -> Path:
    """A structurally valid PDF with /Count 0 (pymupdf refuses to save one)."""
    body = (
        b"%PDF-1.4\n"
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        b"2 0 obj << /Type /Pages /Kids [] /Count 0 >> endobj\n"
        b"trailer << /Root 1 0 R >>\n"
        b"%%EOF\n"
    )
    path.write_bytes(body)
    return path


def make_encrypted(path: Path, seed: Path) -> Path:
    doc = pymupdf.open(str(seed))
    doc.save(str(path), encryption=pymupdf.PDF_ENCRYPT_AES_256,
             owner_pw="owner", user_pw="secret")
    doc.close()
    return path


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class TechnicalGate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_a04_broken_stream_rejected(self):
        result = validate_pdf_technical(make_broken(self.dir / "broken.pdf"))
        self.assertEqual(result.status, "INVALID_PDF")

    def test_a04_header_only_rejected(self):
        path = self.dir / "header.pdf"
        path.write_bytes(b"%PDF-1.7\n%%EOF\n")
        result = validate_pdf_technical(path)
        self.assertEqual(result.status, "INVALID_PDF")

    def test_a04_zero_page_rejected(self):
        result = validate_pdf_technical(make_empty(self.dir / "empty.pdf"))
        self.assertEqual(result.status, "INVALID_PDF")

    def test_a04_encrypted_reported(self):
        seed = make_pdf(self.dir / "seed.pdf", ["Secret"])
        result = validate_pdf_technical(make_encrypted(self.dir / "locked.pdf", seed))
        self.assertEqual(result.status, "ENCRYPTED")

    def test_a05_http_error_page_is_suspicious(self):
        page = make_pdf(self.dir / "403.pdf", ["403 Forbidden", "Institutional Access Required"])
        result = validate_pdf_technical(page)
        self.assertEqual(result.status, "SUSPICIOUS_CONTENT")
        self.assertIn("HTTP_403", result.anomalies)
        self.assertIn("INSTITUTIONAL_ACCESS", result.anomalies)

    def test_a05_sign_in_page_is_suspicious(self):
        page = make_pdf(self.dir / "signin.pdf", ["Sign in to access", "Purchase PDF"])
        result = validate_pdf_technical(page)
        self.assertEqual(result.status, "SUSPICIOUS_CONTENT")

    def test_a08_image_only_is_ok_not_broken(self):
        page = make_pdf(self.dir / "scan.pdf", [], image_only=True)
        result = validate_pdf_technical(page)
        self.assertEqual(result.status, "OK")
        self.assertTrue(result.is_image_scan)
        self.assertFalse(result.has_text_layer)


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class DualGate(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, path, target, **kwargs):
        return validate_candidate(path, target, **kwargs)

    def test_a06_doi_conflict(self):
        page = make_pdf(self.dir / "conflict.pdf",
                        ["Title", "doi:10.9999/other-work", "Zhang Wei", "2020"])
        outcome = self._run(page, WorkTarget(doi="10.1234/alpha", title="Title",
                                             first_author_family="Zhang", year=2020))
        self.assertEqual(outcome.identity.method, "CONFLICT")
        self.assertEqual(outcome.identity.evidence["reason"], "doi_conflict")
        self.assertIn("10.9999/other-work", outcome.identity.evidence["conflict"]["found_dois"])
        self.assertEqual(outcome.decision, "NEED_REVIEW")

    def test_a06_doi_match(self):
        page = make_pdf(self.dir / "match.pdf", ["doi:10.1234/alpha", "Zhang Wei", "2020"])
        outcome = self._run(page, WorkTarget(doi="10.1234/alpha"))
        self.assertEqual(outcome.identity.method, "MATCHED_BY_DOI")
        self.assertEqual(outcome.decision, "VERIFIED")
        self.assertTrue(outcome.passed)

    def test_a07_book_target_but_chapter_candidate(self):
        page = make_pdf(self.dir / "chapter.pdf", ["Chapter 3", "Some section body", "2020"])
        outcome = self._run(page, WorkTarget(title="Big Book", kind="BOOK", edition="2nd Edition"))
        self.assertEqual(outcome.identity.method, "CONFLICT")
        self.assertEqual(outcome.identity.evidence["reason"], "kind_conflict")
        self.assertEqual(outcome.decision, "NEED_REVIEW")

    def test_a07_edition_conflict(self):
        page = make_pdf(self.dir / "ed3.pdf", ["Big Book", "3rd Edition", "Zhang", "2020"])
        outcome = self._run(page, WorkTarget(title="Big Book", kind="BOOK",
                                             edition="2nd Edition", year=2020))
        self.assertEqual(outcome.identity.method, "CONFLICT")
        self.assertEqual(outcome.identity.evidence["reason"], "edition_conflict")

    def test_a08_composite_evidence_verified(self):
        page = make_pdf(self.dir / "composite.pdf",
                        ["Deep Learning for Testing", "Zhang Wei", "2020"])
        outcome = self._run(page, WorkTarget(title="Deep Learning for Testing",
                                             first_author_family="Zhang", year=2020))
        self.assertEqual(outcome.identity.method, "MATCHED_BY_COMPOSITE_EVIDENCE")
        self.assertEqual(outcome.decision, "VERIFIED")

    def test_a08_title_only_is_insufficient(self):
        page = make_pdf(self.dir / "titleonly.pdf", ["Deep Learning for Testing"])
        outcome = self._run(page, WorkTarget(title="Deep Learning for Testing",
                                             first_author_family="Zhang", year=2020))
        self.assertEqual(outcome.identity.method, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(outcome.decision, "NEED_REVIEW")

    def test_a08_scan_is_insufficient_not_invalid(self):
        page = make_pdf(self.dir / "scan.pdf", [], image_only=True)
        outcome = self._run(page, WorkTarget(title="Anything", year=2000))
        self.assertEqual(outcome.tech.status, "OK")
        self.assertTrue(outcome.tech.is_image_scan)
        self.assertEqual(outcome.identity.method, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(outcome.decision, "NEED_REVIEW")

    def test_a04_invalid_pdf_decision(self):
        outcome = self._run(make_broken(self.dir / "broken.pdf"), WorkTarget(title="X"))
        self.assertEqual(outcome.decision, "INVALID_PDF")
        self.assertFalse(outcome.passed)


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class CacheAndPersistence(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = init_portable_root(self.root / "portable")
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.root))
        self.job = self.db.create_job("lib-a", "ACQUIRE")
        self.item = self.db.add_job_item(self.job, "10.1234/alpha", "openalex")
        self.pdf = make_pdf(self.root / "ok.pdf", ["doi:10.1234/alpha", "Zhang", "2020"])

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_cache_skips_rendering_and_version_bump_invalidates(self):
        backend = PyMuPdfBackend()
        target = WorkTarget(doi="10.1234/alpha")

        validate_candidate(self.pdf, target, db=self.db, backend=backend)
        first = backend.render_calls
        self.assertGreater(first, 0)

        validate_candidate(self.pdf, target, db=self.db, backend=backend)
        self.assertEqual(backend.render_calls, first, "second run must hit the cache")

        validate_candidate(self.pdf, target, db=self.db, backend=backend,
                           validator_version=VALIDATOR_VERSION + "-next")
        self.assertGreater(backend.render_calls, first, "version bump must re-render")

    def test_byte_change_invalidates_cache(self):
        backend = PyMuPdfBackend()
        target = WorkTarget(doi="10.1234/alpha")
        validate_candidate(self.pdf, target, db=self.db, backend=backend)
        before = backend.render_calls

        with open(self.pdf, "ab") as stream:
            stream.write(b"%")
        validate_candidate(self.pdf, target, db=self.db, backend=backend)
        self.assertGreater(backend.render_calls, before)

    def test_job_item_reaches_verified_never_success(self):
        validate_candidate(self.pdf, WorkTarget(doi="10.1234/alpha"), db=self.db,
                           job_item_id=self.item)
        item = self.db.list_job_items(self.job)[0]
        self.assertEqual(item["state"], "VERIFIED")
        self.assertNotEqual(item["state"], "SUCCESS")
        self.assertEqual(len(self.db.list_identity_evidence()), 1)

    def test_need_review_does_not_advance_to_success(self):
        page = make_pdf(self.root / "review.pdf", ["403 Forbidden"])
        validate_candidate(page, WorkTarget(title="x"), db=self.db, job_item_id=self.item)
        item = self.db.list_job_items(self.job)[0]
        self.assertEqual(item["state"], "PENDING")
        self.assertNotEqual(item["state"], "SUCCESS")


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class ValidateCli(unittest.TestCase):
    def _run(self, argv):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(argv)
        return code, json.loads(stream.getvalue())

    def test_cli_verified_and_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            good = make_pdf(base / "good.pdf", ["doi:10.1234/alpha", "Zhang", "2020"])
            before = (good.stat().st_mtime_ns, good.stat().st_size)
            digest_before = __import__("hashlib").sha256(good.read_bytes()).hexdigest()

            code, out = self._run(["validate", "--file", str(good),
                                   "--doi", "10.1234/alpha", "--json"])
            self.assertEqual(code, 0, out)
            self.assertEqual(out["decision"], "VERIFIED")

            after = (good.stat().st_mtime_ns, good.stat().st_size)
            self.assertEqual(before, after, "validation must not touch the input file")
            self.assertEqual(digest_before,
                             __import__("hashlib").sha256(good.read_bytes()).hexdigest())

            bad = make_pdf(base / "bad.pdf", ["403 Forbidden"])
            code, out = self._run(["validate", "--file", str(bad), "--title", "x", "--json"])
            self.assertEqual(code, cli.EXIT_NEED_REVIEW)
            self.assertEqual(out["decision"], "NEED_REVIEW")

            broken = make_broken(base / "broken.pdf")
            code, out = self._run(["validate", "--file", str(broken), "--json"])
            self.assertEqual(code, cli.EXIT_INVALID_PDF)
            self.assertEqual(out["decision"], "INVALID_PDF")


if __name__ == "__main__":
    unittest.main()
