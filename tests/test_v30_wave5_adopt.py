"""V3.1 Wave 5：存量文献库原地扫描归档引擎的离线验收。

守六件事：

1. **四级身份提取是确定性的**：PDF 元数据 / 正文前部 DOI（参考文献区被截断，
   被引 DOI 绝不会变成本文 DOI）、文件名 DOI、``Author - Year - Title`` 与
   ``Year - Title``（零编造作者）、以及兜底的 ``adopt_stem``；
2. **Phase A 对磁盘零改动**：扫描前后每个文件的大小、mtime 与 SHA-256 完全一致，
   ``.part`` 只计数不删除，子库目录与隐藏目录被排除，重复扫描只做增量；
3. **体检结论正确**：损坏 / 单页预览 / 扫描件 / 同 SHA-256 重复分组都进报告；
4. **Phase B 严守 ADR-0002**：高置信才合并，且当 DOI 已存在于别的学科库时把链接
   与证据无损迁移过去，绝不撞 ``UNIQUE(doi)``；低置信一律保持 ``doi = NULL``；
5. **CLI 与 Server API 都可用**：``litman adopt``、``litman library remove`` 的
   安全守卫，以及 ``/unindexed-probe``、``/adopt``、``/adopt/status``、``/adopt/cancel``；
6. **全程离线**：没有任何真实网络请求、没有弹出阅读器、没有删除用户文件。
"""

import asyncio
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

import pymupdf  # noqa: E402
from aiohttp import ClientSession  # noqa: E402

from litman.adoption import (  # noqa: E402
    AdoptOptions,
    adopt_library,
    enrich_doi_bibliography,
    identify,
    parse_filename_identity,
    probe_pdf,
    remove_library,
    resolve_missing_dois,
    run_adoption,
)
from litman.adoption.extract import (  # noqa: E402
    clean_title,
    doi_from_filename,
    doi_from_front_text,
    strip_reference_section,
)
from litman.db import Database, DatabaseError  # noqa: E402
from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402


# --------------------------------------------------------------------------- #
# fixtures
# --------------------------------------------------------------------------- #


def make_pdf(path: Path, text: str = "Body text " * 40, *, meta: dict | None = None,
             pages: int = 2, image_only: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = pymupdf.open()
    for _ in range(pages):
        page = document.new_page()
        if image_only:
            pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 80, 80), 0)
            pixmap.set_rect(pixmap.irect, (30, 60, 90))
            page.insert_image(pymupdf.Rect(72, 72, 272, 272), pixmap=pixmap)
        else:
            page.insert_text((72, 72), text)
    if meta:
        document.set_metadata(meta)
    document.save(str(path))
    document.close()
    return path


def disk_fingerprint(root: Path) -> dict:
    """size + mtime_ns + sha256 for every file; the zero-change assertion uses this."""
    out = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_file():
            stat = path.stat()
            out[str(path.relative_to(root)).replace("\\", "/")] = (
                stat.st_size, stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest())
    return out


class _Portable:
    """Minimal portable root + library pair for the engine tests."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.root = base / "portable"
        self.root.mkdir(parents=True, exist_ok=True)
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.library = base / "library"
        self.library.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.root)

    def close(self) -> None:
        self.db.close()


class _FakeClient:
    """Injectable HTTP client: ``get(url) -> (status, payload)``, records every URL."""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list = []

    def get(self, url: str) -> tuple:
        self.calls.append(url)
        return self.handler(url)


# --------------------------------------------------------------------------- #
# 1. extraction
# --------------------------------------------------------------------------- #


class FilenameIdentityTests(unittest.TestCase):
    def test_author_year_title(self):
        parsed = parse_filename_identity("Smith - 2010 - A study of things")
        self.assertEqual(parsed["first_author_family"], "Smith")
        self.assertEqual(parsed["year"], 2010)
        self.assertEqual(parsed["title"], "A study of things")

    def test_multiword_and_hyphenated_surnames_keep_the_particles(self):
        self.assertEqual(parse_filename_identity("van der Berg - 1999 - Deep water")
                         ["first_author_family"], "van der Berg")
        self.assertEqual(parse_filename_identity("Smith-Jones - 2004 - Borders")
                         ["first_author_family"], "Smith-Jones")

    def test_et_al_is_stripped_not_invented(self):
        parsed = parse_filename_identity("Smith et al. - 2020 - Team paper")
        self.assertEqual(parsed["first_author_family"], "Smith")

    def test_year_only_prefix_never_invents_an_author(self):
        parsed = parse_filename_identity("2015 - Annual review of stuff")
        self.assertIsNone(parsed["first_author_family"])
        self.assertEqual(parsed["year"], 2015)
        self.assertEqual(parsed["title"], "Annual review of stuff")

    def test_html_entities_and_markup_are_cleaned_for_display_only(self):
        parsed = parse_filename_identity(
            "Smith - 2020 - Title with &lt;i&gt;italics&lt;/i&gt; and &amp; entity")
        self.assertEqual(parsed["title"], "Title with italics and & entity")
        self.assertEqual(clean_title("A <xref ref-type=\"bibr\">study</xref> of _i_Things_scp_"),
                         "A study of Things")

    def test_an_unparseable_stem_is_reported_as_unmatched(self):
        parsed = parse_filename_identity("random_scan_0042")
        self.assertFalse(parsed["matched"])
        self.assertIsNone(parsed["first_author_family"])
        self.assertIsNone(parsed["year"])

    def test_filename_doi_restores_the_lost_slash(self):
        self.assertEqual(doi_from_filename("10.1016_j.baae.2010.02.002"),
                         "10.1016/j.baae.2010.02.002")
        self.assertEqual(doi_from_filename("10.1021__acsomega.9b00270"),
                         "10.1021/acsomega.9b00270")
        self.assertIsNone(doi_from_filename("Smith - 2010 - No doi here"))


class PdfExtractionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_metadata_doi_is_level_one(self):
        path = make_pdf(self.base / "Smith - 2011 - Great paper.pdf",
                        meta={"subject": "doi:10.1016/j.baae.2010.02.002"})
        identity = identify(path)
        self.assertEqual(identity.doi, "10.1016/j.baae.2010.02.002")
        self.assertEqual(identity.method, "adopt_pdf_doi")
        self.assertEqual(identity.first_author_family, "Smith")
        self.assertEqual(identity.evidence_method, "MATCHED_BY_DOI")

    def test_body_doi_is_found_but_a_cited_doi_in_references_is_not(self):
        path = self.base / "2019 - Second title.pdf"
        document = pymupdf.open()
        first = document.new_page()
        first.insert_text((72, 72), "Opening text without any identifier. " * 3)
        first.insert_text((72, 300), "The article itself is doi:10.1234/real.article .")
        second = document.new_page()
        second.insert_text((72, 72), "References\n1. Someone 2019 doi:10.9999/wrong.cited\n"
                                     + "ref " * 60)
        document.save(str(path))
        document.close()

        probe = probe_pdf(path)
        self.assertEqual(doi_from_front_text(probe.front_text), "10.1234/real.article")
        self.assertNotIn("10.9999/wrong.cited",
                         doi_from_front_text(probe.front_text) or "")

    def test_references_heading_truncates_the_window(self):
        text = ("Front matter. " * 20) + "\nReferences\n1. Smith 2010 doi:10.9999/nope\n"
        window = strip_reference_section(text)
        self.assertNotIn("References", window)
        self.assertNotIn("10.9999/nope", window)

    def test_a_table_of_contents_line_does_not_truncate(self):
        text = "Contents\nReferences .......... 45\n" + ("Body text. " * 40)
        self.assertIn("Body text.", strip_reference_section(text))

    def test_stem_fallback_is_flagged_unidentified(self):
        path = make_pdf(self.base / "random_scan_0042.pdf")
        identity = identify(path)
        self.assertIsNone(identity.doi)
        self.assertEqual(identity.method, "adopt_stem")
        self.assertEqual(identity.evidence_method, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(identity.bib()["adopt_identity"], "unidentified")
        self.assertEqual(identity.title, "random_scan_0042")

    def test_tech_states_are_corrupt_single_page_scan_and_verified(self):
        corrupt = self.base / "broken.pdf"
        corrupt.write_bytes(b"this is not a pdf")
        self.assertEqual(probe_pdf(corrupt).tech_state, "CORRUPT")

        single = make_pdf(self.base / "preview.pdf", pages=1)
        self.assertEqual(probe_pdf(single).tech_state, "SINGLE_PAGE")

        scan = make_pdf(self.base / "scan.pdf", pages=2, image_only=True)
        probe = probe_pdf(scan)
        self.assertTrue(probe.is_image_scan)
        self.assertEqual(probe.tech_state, "SCAN")

        good = make_pdf(self.base / "good.pdf", pages=3)
        self.assertEqual(probe_pdf(good).tech_state, "VERIFIED")


# --------------------------------------------------------------------------- #
# 2. Phase A
# --------------------------------------------------------------------------- #


class PhaseATests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.pack = _Portable(self.base)
        self.library = self.pack.library
        self.child = self.library / "child"
        self.child.mkdir()

        make_pdf(self.library / "Smith - 2011 - Great paper.pdf",
                 meta={"subject": "doi:10.1016/j.baae.2010.02.002"})
        make_pdf(self.library / "2019 - Second title.pdf")
        make_pdf(self.library / "10.1021__acsomega.9b00270.pdf")
        make_pdf(self.library / "preview.pdf", pages=1)
        make_pdf(self.library / "scan.pdf", pages=2, image_only=True)
        dupe = make_pdf(self.library / "dupe-a.pdf", "Same bytes " * 30)
        shutil.copyfile(dupe, self.library / "dupe-b.pdf")
        (self.library / "broken.pdf").write_bytes(b"not a pdf")
        (self.library / "notes.txt").write_text("ignore me", encoding="utf-8")
        (self.library / "partial.pdf.part").write_bytes(b"partial download")
        make_pdf(self.child / "child - 2020 - Nested.pdf")
        make_pdf(self.library / ".hidden" / "hidden.pdf")
        make_pdf(self.library / "_imported" / "old.pdf")

        self.pack.db.register_library("main", "Main", str(self.library))
        self.pack.db.register_library("child", "Child", str(self.child))

    def tearDown(self):
        self.pack.close()
        self._tmp.cleanup()

    def test_scan_indexes_pdfs_and_changes_nothing_on_disk(self):
        before = disk_fingerprint(self.library)
        result = adopt_library(self.pack.db, self.pack.root, "main",
                               AdoptOptions(workers=2))
        after = disk_fingerprint(self.library)

        self.assertEqual(before, after, "adopt must never touch a single byte on disk")
        self.assertEqual(result["files_touched"], 0)
        self.assertEqual(result["adopted"], 8)
        self.assertEqual(result["corrupt"], 1)
        self.assertEqual(result["single_page"], 1)
        self.assertEqual(result["image_scan"], 1)
        self.assertEqual(result["ignored_non_pdf"], 1)
        self.assertEqual(result["ignored_part_files"], 1)
        self.assertEqual(result["duplicate_sha256_groups"], 1)
        # child/, .hidden/ and _imported/ are all outside this library's scope.
        self.assertEqual(result["total_pdfs"], 8)
        rows = {row["rel_path"] for row in self.pack.db._conn.execute(
            "SELECT rel_path FROM files WHERE library_id = 'main'")}
        self.assertNotIn("child/child - 2020 - Nested.pdf", rows)
        self.assertFalse(any(path.startswith(".hidden") for path in rows))
        self.assertFalse(any(path.startswith("_imported") for path in rows))
        self.assertTrue(Path(result["report_path"]).is_file())
        report = json.loads(Path(result["report_path"]).read_text(encoding="utf-8"))
        self.assertEqual(report["summary"]["total_pdfs"], 8)
        self.assertEqual(report["summary"]["duplicate_sha256_groups"], 1)
        self.assertEqual(report["corrupt_files"]["count"], 1)

    def test_second_scan_is_a_no_op_and_a_changed_file_is_reindexed(self):
        adopt_library(self.pack.db, self.pack.root, "main", AdoptOptions(workers=2))
        second = adopt_library(self.pack.db, self.pack.root, "main",
                               AdoptOptions(workers=2))
        self.assertEqual(second["skipped"], 8)
        self.assertEqual(second["adopted"], 0)
        self.assertEqual(second["updated"], 0)

        make_pdf(self.library / "2019 - Second title.pdf", "Changed content " * 40)
        third = adopt_library(self.pack.db, self.pack.root, "main",
                              AdoptOptions(workers=2))
        self.assertEqual(third["updated"], 1)
        self.assertEqual(third["skipped"], 7)
        # The update must reuse the existing work row, not fork a duplicate.
        self.assertEqual(self.pack.db._conn.execute(
            "SELECT COUNT(*) AS n FROM works").fetchone()["n"], 8)

    def test_dry_run_writes_nothing(self):
        result = adopt_library(self.pack.db, self.pack.root, "main",
                               AdoptOptions(workers=2, dry_run=True))
        self.assertEqual(result["adopted"], 0)
        self.assertEqual(self.pack.db._conn.execute(
            "SELECT COUNT(*) AS n FROM files").fetchone()["n"], 0)
        self.assertIsNone(result["report_path"])

    def test_limit_caps_one_run_and_the_next_run_continues(self):
        first = adopt_library(self.pack.db, self.pack.root, "main",
                              AdoptOptions(workers=2, limit=3))
        self.assertEqual(first["processed"], 3)
        second = adopt_library(self.pack.db, self.pack.root, "main",
                               AdoptOptions(workers=2))
        self.assertEqual(second["adopted"], 5)
        self.assertEqual(second["skipped"], 3)

    def test_identity_evidence_records_the_adopt_method(self):
        adopt_library(self.pack.db, self.pack.root, "main", AdoptOptions(workers=2))
        row = self.pack.db._conn.execute(
            "SELECT ie.method, ie.evidence_json FROM identity_evidence ie"
            " JOIN work_files wf ON wf.work_id = ie.work_id"
            " JOIN files f ON f.id = wf.file_id"
            " WHERE f.rel_path = 'Smith - 2011 - Great paper.pdf'").fetchone()
        evidence = json.loads(row["evidence_json"])
        self.assertEqual(row["method"], "MATCHED_BY_DOI")
        self.assertEqual(evidence["adopt_method"], "adopt_pdf_doi")

    def test_cancel_stops_the_run_but_keeps_finished_batches(self):
        import threading

        cancel = threading.Event()
        cancel.set()
        result = adopt_library(self.pack.db, self.pack.root, "main",
                               AdoptOptions(workers=2, cancel_event=cancel))
        self.assertTrue(result["cancelled"])
        self.assertLess(result["adopted"], 8)


# --------------------------------------------------------------------------- #
# 3. Phase B
# --------------------------------------------------------------------------- #


class PhaseBBibliographyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.pack = _Portable(Path(self._tmp.name))
        self.pack.db.register_library("main", "Main", str(self.pack.library))

    def tearDown(self):
        self.pack.close()
        self._tmp.cleanup()

    def _work_with_file(self, *, doi, title, rel):
        path = make_pdf(self.pack.library / rel, "Body " * 40)
        db = self.pack.db
        work_id = db.upsert_work(doi=doi, title=title, first_author_family="Smith",
                                 year=2020, bib={"adopt_method": "adopt_pdf_doi"})
        file_id = db.upsert_file(library_id="main", rel_path=rel,
                                 size_bytes=path.stat().st_size,
                                 sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                                 mtime_ns=path.stat().st_mtime_ns,
                                 tech_state="VERIFIED", validator_version="test")
        db.link_work_file(work_id, file_id, "main", is_primary=True)
        return work_id, file_id

    def test_b1_fills_the_bibliography_and_never_asks_twice(self):
        self._work_with_file(doi="10.1016/j.baae.2010.02.002", title="Great paper",
                             rel="Great paper.pdf")
        client = _FakeClient(lambda url: (200, {"results": [{
            "doi": "https://doi.org/10.1016/j.baae.2010.02.002",
            "title": "Great paper",
            "publication_year": 2010,
            "type": "article",
            "primary_location": {"source": {"display_name": "Basic and Applied Ecology"}},
            "biblio": {"volume": "11", "first_page": "1", "last_page": "9"},
            "authorships": [{"author": {"display_name": "Jane Smith"}},
                            {"author": {"display_name": "John Doe"}}],
        }]}))
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0)
        self.assertEqual(result["enriched"], 1)
        row = self.pack.db._conn.execute(
            "SELECT bib_json, title, first_author_family FROM works").fetchone()
        bib = json.loads(row["bib_json"])
        self.assertEqual(bib["journal"], "Basic and Applied Ecology")
        self.assertEqual(bib["volume"], "11")
        self.assertEqual(bib["pages"], "1-9")
        self.assertEqual(len(bib["authors"]), 2)
        self.assertIs(bib["adopt_bib_enriched"], True)
        self.assertEqual(row["title"], "Great paper")

        again = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                        polite_delay=0)
        self.assertEqual(again["enriched"], 0)
        self.assertEqual(len(client.calls), 1, "a completed work must not be re-queried")

    def test_b1_batches_fifty_dois_per_request(self):
        for index in range(51):
            self._work_with_file(doi="10.5555/work.%02d" % index,
                                 title="Work %02d" % index,
                                 rel="work-%02d.pdf" % index)

        client = _FakeClient(lambda url: (200, {"results": []}))
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0)
        self.assertEqual(result["not_found"], 51)
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(client.calls[0].count("https://doi.org/10.5555"), 50)
        self.assertEqual(client.calls[1].count("https://doi.org/10.5555"), 1)
        self.assertNotIn("|doi:", client.calls[0])
        self.assertIn("per-page=50", client.calls[0])


class PhaseBDioTests(unittest.TestCase):
    TITLE = "Deep learning for plant identification"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.pack = _Portable(Path(self._tmp.name))
        self.pack.db.register_library("main", "Main", str(self.pack.library))
        self.pack.db.register_library("other", "Other", str(self.pack.library / "other"))
        (self.pack.library / "other").mkdir()

    def tearDown(self):
        self.pack.close()
        self._tmp.cleanup()

    def _unidentified(self):
        path = make_pdf(self.pack.library / "2019 - Deep learning for plant identification.pdf",
                        "Body " * 40)
        db = self.pack.db
        work_id = db.upsert_work(doi=None, title=self.TITLE,
                                 first_author_family="Smith", year=2019)
        file_id = db.upsert_file(library_id="main", rel_path=path.name,
                                 size_bytes=path.stat().st_size,
                                 sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                                 mtime_ns=path.stat().st_mtime_ns,
                                 tech_state="VERIFIED", validator_version="test")
        db.link_work_file(work_id, file_id, "main", is_primary=True)
        return work_id, file_id

    def _existing(self, doi="10.1234/abc.2020"):
        other = make_pdf(self.pack.library / "other" / "existing.pdf", "Body " * 40)
        db = self.pack.db
        work_id = db.upsert_work(doi=doi, title=self.TITLE,
                                 first_author_family="Smith", year=2019)
        file_id = db.upsert_file(library_id="other", rel_path="existing.pdf",
                                 size_bytes=other.stat().st_size,
                                 sha256=hashlib.sha256(other.read_bytes()).hexdigest(),
                                 mtime_ns=other.stat().st_mtime_ns,
                                 tech_state="VERIFIED", validator_version="test")
        db.link_work_file(work_id, file_id, "other", is_primary=True)
        return work_id, file_id

    def _client(self, *, year=2019, family="Smith", title=None):
        def handler(url: str):
            if "search=" in url:
                return 200, {"results": [{
                    "doi": "https://doi.org/10.1234/abc.2020",
                    "title": title or self.TITLE,
                    "publication_year": year,
                    "authorships": [{"author": {"display_name": "%s, Jane" % family}}],
                }]}
            return 200, {"message": {"items": []}}

        return _FakeClient(handler)

    def test_high_confidence_merges_into_the_existing_work_without_unique_violation(self):
        existing_id, existing_file = self._existing()
        work_id, file_id = self._unidentified()
        result = resolve_missing_dois(self.pack.db, "main", client=self._client(),
                                      polite_delay=0)
        self.assertEqual(result["resolved"], 1)
        self.assertEqual(result["unverified"], 0)

        works = self.pack.db._conn.execute(
            "SELECT id, doi FROM works ORDER BY id").fetchall()
        self.assertEqual(len(works), 1)
        self.assertEqual(works[0]["id"], existing_id)
        self.assertEqual(works[0]["doi"], "10.1234/abc.2020")

        links = self.pack.db._conn.execute(
            "SELECT work_id, file_id FROM work_files ORDER BY file_id").fetchall()
        self.assertEqual({(row["work_id"], row["file_id"]) for row in links},
                         {(existing_id, existing_file), (existing_id, file_id)})
        self.assertIsNone(self.pack.db._conn.execute(
            "SELECT id FROM works WHERE id = ?", (work_id,)).fetchone())

        evidence = self.pack.db._conn.execute(
            "SELECT method, evidence_json FROM identity_evidence"
            " WHERE work_id = ? ORDER BY id DESC", (existing_id,)).fetchone()
        self.assertEqual(evidence["method"], "MATCHED_BY_DOI")
        self.assertEqual(json.loads(evidence["evidence_json"])["adopt_method"],
                         "adopt_online_verified")

    def test_low_confidence_keeps_doi_null_and_is_marked_for_review(self):
        self._unidentified()
        result = resolve_missing_dois(
            self.pack.db, "main", polite_delay=0,
            client=self._client(title="A completely different paper about algae"))
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(result["unverified"], 1)
        self.assertEqual(len(result["candidates"]), 1)
        row = self.pack.db._conn.execute("SELECT doi, bib_json FROM works").fetchone()
        self.assertIsNone(row["doi"])
        self.assertEqual(json.loads(row["bib_json"])["adopt_doi_lookup"], "unverified")

    def test_a_wrong_year_is_rejected_even_with_a_matching_title(self):
        self._unidentified()
        result = resolve_missing_dois(self.pack.db, "main", client=self._client(year=2001),
                                      polite_delay=0)
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(result["unverified"], 1)

    def test_nothing_found_is_recorded_so_it_is_not_asked_again(self):
        self._unidentified()
        client = _FakeClient(lambda url: (200, {"results": []}))
        result = resolve_missing_dois(self.pack.db, "main", client=client, polite_delay=0)
        self.assertEqual(result["not_found"], 1)
        row = self.pack.db._conn.execute("SELECT doi, bib_json FROM works").fetchone()
        self.assertIsNone(row["doi"])
        self.assertEqual(json.loads(row["bib_json"])["adopt_doi_lookup"], "not_found")
        calls = len(client.calls)
        resolve_missing_dois(self.pack.db, "main", client=client, polite_delay=0)
        self.assertEqual(len(client.calls), calls)


# --------------------------------------------------------------------------- #
# 4. CLI
# --------------------------------------------------------------------------- #


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.pack = _Portable(self.base)
        make_pdf(self.pack.library / "Smith - 2011 - Great paper.pdf",
                 meta={"subject": "doi:10.1016/j.baae.2010.02.002"})
        make_pdf(self.pack.library / "2019 - Second title.pdf")
        self.pack.db.register_library("main", "Main", str(self.pack.library))
        self.pack.close()

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, argv):
        from litman.cli import main

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = main(argv)
        return code, buffer.getvalue()

    def test_adopt_json_reports_counts_and_zero_disk_changes(self):
        before = disk_fingerprint(self.pack.library)
        code, output = self._run(["adopt", "main", "--portable-root", str(self.pack.root),
                                  "--json", "--workers", "2"])
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["adopted"], 2)
        self.assertEqual(payload["files_touched"], 0)
        self.assertEqual(before, disk_fingerprint(self.pack.library))

    def test_adopt_unknown_library_is_a_stable_error(self):
        code, output = self._run(["adopt", "ghost", "--portable-root",
                                  str(self.pack.root), "--json"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(output)["error"], "E_LIBRARY_MISSING")

    def test_library_remove_refuses_a_non_empty_library(self):
        self._run(["adopt", "main", "--portable-root", str(self.pack.root), "--json"])
        code, output = self._run(["library", "remove", "main", "--portable-root",
                                  str(self.pack.root), "--json"])
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(output)["error"], "E_LIBRARY_NOT_EMPTY")
        self.assertTrue(self.pack.library.is_dir())

    def test_library_remove_reassigns_a_nested_child_and_keeps_every_file(self):
        make_pdf(self.pack.library / "child" / "nested.pdf")
        before = disk_fingerprint(self.pack.library)
        self._run(["adopt", "main", "--portable-root", str(self.pack.root), "--json"])
        self.pack_db = Database(self.pack.root)
        self.pack_db.register_library("child", "Child", str(self.pack.library / "child"))
        self.pack_db.close()
        code, output = self._run(["library", "remove", "main", "--reassign-children",
                                  "--portable-root", str(self.pack.root), "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["files_touched"], 0)
        self.assertEqual(payload["removed"], "main")
        self.assertEqual(before, disk_fingerprint(self.pack.library))

        database = Database(self.pack.root)
        try:
            self.assertIsNone(database.get_library("main"))
            rows = database._conn.execute(
                "SELECT rel_path FROM files WHERE library_id = 'child'").fetchall()
            self.assertEqual([row["rel_path"] for row in rows], ["nested.pdf"])
            self.assertEqual(database._conn.execute(
                "SELECT COUNT(*) AS n FROM works").fetchone()["n"], 1)
        finally:
            database.close()


# --------------------------------------------------------------------------- #
# 5. Server API
# --------------------------------------------------------------------------- #


class AdoptApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.root.mkdir()
        paths = init_portable_root(self.root)
        save_config(paths, PortableConfig())
        self.library = base / "library"
        self.library.mkdir()
        make_pdf(self.library / "Smith - 2011 - Great paper.pdf",
                 meta={"subject": "doi:10.1016/j.baae.2010.02.002"})
        make_pdf(self.library / "2019 - Second title.pdf")
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.opened: list = []

        from litman.server.app import start_server

        self.handle = await start_server(self.root, self.web, opener=self.opened.append)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.session = ClientSession()
        await self.call("POST", "/api/libraries", json_body={
            "name": "Main", "path": str(self.library)})

    async def asyncTearDown(self):
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    def headers(self) -> dict:
        return {"X-Litman-Token": self.handle.token}

    async def call(self, method: str, path: str, *, json_body=None):
        async with self.session.request(method, self.base + path, json=json_body,
                                        headers=self.headers()) as response:
            return response.status, await response.json()

    async def _wait_for_completion(self, timeout: float = 20.0) -> dict:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            status, payload = await self.call("GET", "/api/libraries/adopt/status")
            self.assertEqual(status, 200)
            if not payload["running"]:
                return payload
            await asyncio.sleep(0.1)
        self.fail("adopt did not finish in time")

    async def test_probe_then_adopt_then_works(self):
        before = disk_fingerprint(self.library)
        status, probe = await self.call("GET", "/api/libraries/main/unindexed-probe")
        self.assertEqual(status, 200)
        self.assertTrue(probe["has_unindexed"])
        self.assertEqual(probe["indexed_files"], 0)

        status, started = await self.call("POST", "/api/libraries/main/adopt",
                                          json_body={"workers": 2})
        self.assertEqual(status, 202)
        self.assertTrue(started["started"])

        done = await self._wait_for_completion()
        self.assertIsNone(done["error"])
        self.assertEqual(done["library_id"], "main")
        self.assertEqual(done["adopted"], 2)
        self.assertTrue(Path(done["report_path"]).is_file())
        self.assertEqual(before, disk_fingerprint(self.library))

        status, probe = await self.call("GET", "/api/libraries/main/unindexed-probe")
        self.assertFalse(probe["has_unindexed"])
        self.assertEqual(probe["indexed_files"], 2)

        status, works = await self.call("GET", "/api/libraries/main/works")
        self.assertEqual(status, 200)
        self.assertEqual(works["counts"]["works"], 2)

    async def test_busy_batch_returns_409(self):
        from litman.server import db_access

        db_access.set_stage2_busy(True)
        try:
            status, payload = await self.call("POST", "/api/libraries/main/adopt",
                                              json_body={})
        finally:
            db_access.set_stage2_busy(False)
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"], "E_ADOPT_BUSY")

    async def test_status_and_cancel_are_idle_safe(self):
        status, payload = await self.call("GET", "/api/libraries/adopt/status")
        self.assertEqual(status, 200)
        self.assertFalse(payload["running"])
        self.assertIn("phase", payload)
        status, payload = await self.call("POST", "/api/libraries/adopt/cancel")
        self.assertEqual(status, 200)
        self.assertFalse(payload["cancelled"])

    async def test_every_adopt_route_needs_the_token(self):
        for method, path in (("GET", "/api/libraries/main/unindexed-probe"),
                             ("POST", "/api/libraries/main/adopt"),
                             ("GET", "/api/libraries/adopt/status"),
                             ("POST", "/api/libraries/adopt/cancel")):
            async with self.session.request(method, self.base + path) as response:
                self.assertEqual(response.status, 401, path)

    async def test_enrich_only_does_not_rescan(self):
        await self.call("POST", "/api/libraries/main/adopt", json_body={"workers": 1})
        await self._wait_for_completion()
        before = disk_fingerprint(self.library)
        status, payload = await self.call(
            "POST", "/api/libraries/main/adopt",
            json_body={"enrich_only": True, "enrich_bib": False, "resolve_doi": False})
        self.assertEqual(status, 202)
        done = await self._wait_for_completion()
        self.assertEqual(done["adopted"], 0)
        self.assertEqual(before, disk_fingerprint(self.library))


class Wave51RegressionTests(unittest.TestCase):
    """Hotfix 5.1: OpenAlex OR syntax, transient errors must not poison rows."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.pack = _Portable(Path(self._tmp.name))
        self.pack.db.register_library("main", "Main", str(self.pack.library))

    def tearDown(self):
        self.pack.close()
        self._tmp.cleanup()

    def _work(self, doi, title, rel):
        path = make_pdf(self.pack.library / rel, "Body " * 20)
        db = self.pack.db
        work_id = db.upsert_work(doi=doi, title=title, first_author_family="Smith",
                                 year=2020)
        file_id = db.upsert_file(library_id="main", rel_path=rel,
                                 size_bytes=path.stat().st_size,
                                 sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                                 mtime_ns=path.stat().st_mtime_ns,
                                 tech_state="VERIFIED", validator_version="test")
        db.link_work_file(work_id, file_id, "main", is_primary=True)
        return work_id

    def _bib(self):
        return json.loads(self.pack.db._conn.execute(
            "SELECT bib_json FROM works ORDER BY id LIMIT 1").fetchone()["bib_json"])

    def test_batch_filter_uses_one_doi_prefix(self):
        from litman.adoption.enrich import _openalex_batch_url

        url = _openalex_batch_url(["10.1/a", "10.2/b"])
        self.assertIn("filter=doi:https://doi.org/10.1/a|https://doi.org/10.2/b", url)
        self.assertNotIn("|doi:", url)
        single = _openalex_batch_url(["10.1/a"])
        self.assertIn("filter=doi:https://doi.org/10.1/a", single)

    def test_b1_http_400_does_not_mark_not_found_and_succeeds_later(self):
        for index in range(2):
            self._work("10.5555/w%d" % index, "Work %d" % index, "w%d.pdf" % index)
        failing = _FakeClient(lambda url: (400, {}))
        result = enrich_doi_bibliography(self.pack.db, "main", client=failing,
                                         polite_delay=0)
        self.assertEqual(result["transient_errors"], 1)
        self.assertEqual(result["not_found"], 0)
        bibs = [json.loads(row["bib_json"]) for row in self.pack.db._conn.execute(
            "SELECT bib_json FROM works")]
        self.assertFalse([b for b in bibs if "adopt_bib_enriched" in b])

        healthy = _FakeClient(lambda url: (200, {"results": [
            {"doi": "https://doi.org/10.5555/w0", "title": "Work 0",
             "publication_year": 2020, "primary_location": {"source": {
                 "display_name": "Journal of Tests"}},
             "authorships": [{"author": {"display_name": "Jane Smith"}}]}]}))
        again = enrich_doi_bibliography(self.pack.db, "main", client=healthy,
                                        polite_delay=0)
        self.assertEqual(again["transient_errors"], 0)
        self.assertGreaterEqual(again["enriched"], 1)

    def test_b2_falls_back_to_crossref_when_openalex_scores_are_low(self):
        self._work(None, "Deep learning for plant identification", "p.pdf")

        def handler(url: str):
            if "api.openalex.org" in url:
                return 200, {"results": [{
                    "doi": "https://doi.org/10.9/wrong",
                    "title": "An unrelated paper about algae",
                    "publication_year": 2020,
                    "authorships": [{"author": {"display_name": "Doe, J"}}]}]}
            return 200, {"message": {"items": [{
                "DOI": "10.1234/right",
                "title": ["Deep learning for plant identification"],
                "issued": {"date-parts": [[2020]]},
                "author": [{"family": "Smith"}]}]}}

        result = resolve_missing_dois(self.pack.db, "main", client=_FakeClient(handler),
                                      polite_delay=0)
        self.assertEqual(result["resolved"], 1)
        row = self.pack.db._conn.execute("SELECT doi FROM works").fetchone()
        self.assertEqual(row["doi"], "10.1234/right")

    def test_b2_http_error_leaves_the_work_pending(self):
        self._work(None, "Deep learning for plant identification", "e.pdf")
        result = resolve_missing_dois(
            self.pack.db, "main", client=_FakeClient(lambda url: (503, {})),
            polite_delay=0)
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(result["not_found"], 0)
        self.assertGreater(result["transient_errors"], 0)
        self.assertNotIn("adopt_doi_lookup", self._bib())


if __name__ == "__main__":
    unittest.main()
