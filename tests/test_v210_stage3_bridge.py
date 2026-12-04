"""V2.10 Stage-3 bridge: unresolved manifest export + batch staging-directory import.

两条桥各自守住的边界：
    * 出口桥只排除「状态 SUCCESS **且**磁盘上确实有归档文件」的条目；
    * 入口桥只认确定性证据（文件名 / PDF 内嵌 DOI / 复合书目证据），多命中一律
      交回人工，且始终经 ``validate_candidate`` + ``archive_verified`` 落库。
"""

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

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from litman import cli  # noqa: E402
from litman.archive import (  # noqa: E402
    PROCESSED_DIRNAME, ArchiveError, archive_verified, import_manual_directory,
    import_manual_pdf,
)
from litman.db import Database  # noqa: E402
from litman.pipeline.orchestrator import _persist_work_metadata  # noqa: E402
from litman.portable import init_portable_root  # noqa: E402
from litman.reporting import (  # noqa: E402
    MANIFEST_SCHEMA, classify_publisher_hint, export_unresolved_manifest,
    suggested_staging_filename,
)
from litman.validation import WorkTarget, validate_candidate  # noqa: E402
from litman.validation.pdf_tech import validate_pdf_technical  # noqa: E402


def make_pdf(path: Path, lines, pages: int = 2) -> Path:
    """合成一份多页 PDF；第 1 页写字，其余页只放正文，避开单页预览拦截。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page()
        y = 72
        for line in (lines if index == 0 else ["Body text continued."]):
            page.insert_text((72, y), line, fontsize=12)
            y += 18
    doc.save(str(path))
    doc.close()
    return path


class PublisherHint(unittest.TestCase):
    def test_known_prefixes(self):
        self.assertEqual(classify_publisher_hint("10.1016/j.gep.2020.119064"), "elsevier")
        self.assertEqual(classify_publisher_hint("10.1002/advs.202001234"), "wiley")
        self.assertEqual(classify_publisher_hint("10.1038/s41586-020-2649-2"), "nature")
        self.assertEqual(classify_publisher_hint("10.1109/TPAMI.2020.1234"), "ieee")

    def test_case_and_whitespace_insensitive(self):
        self.assertEqual(classify_publisher_hint("  10.1017/CBO9780511  "), "cup")

    def test_unknown_and_empty(self):
        for value in (None, "", "   ", "10.9999/whatever"):
            self.assertEqual(classify_publisher_hint(value), "unknown")


class StagingFilename(unittest.TestCase):
    def test_slash_becomes_double_underscore(self):
        self.assertEqual(suggested_staging_filename("10.1016/j.gep.2020.119064"),
                         "10.1016__j.gep.2020.119064.pdf")

    def test_lowercased(self):
        self.assertEqual(suggested_staging_filename("10.1103/PhysRevLett.126.011101"),
                         "10.1103__physrevlett.126.011101.pdf")

    def test_windows_illegal_characters_neutralised(self):
        name = suggested_staging_filename('10.1/a:b*c?d"e<f>g|h\\i')
        self.assertNotIn(":", name)
        self.assertNotIn("*", name)
        self.assertNotIn("?", name)
        self.assertTrue(name.endswith(".pdf"))

    def test_control_characters_stripped(self):
        self.assertEqual(suggested_staging_filename("10.1234/\x00ab\x1fcd"),
                         "10.1234__abcd.pdf")

    def test_empty_doi_still_yields_a_name(self):
        self.assertEqual(suggested_staging_filename(None), "untitled.pdf")
        self.assertEqual(suggested_staging_filename("   "), "untitled.pdf")

    def test_length_capped(self):
        name = suggested_staging_filename("10.1234/" + "x" * 500)
        self.assertLessEqual(len(name), 140)
        self.assertTrue(name.endswith(".pdf"))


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

    def job_with(self, doi, library_id="lib-a", title=None, author=None, year=None,
                 kind="ARTICLE", state=None, job_id=None):
        if job_id is None:
            job_id = self.db.create_job(library_id, "download")
        item_id = self.db.add_job_item(job_id, doi, "discovery")
        if title or author:
            self.db.upsert_work(doi=doi, title=title, first_author_family=author,
                                year=year, kind=kind,
                                bib={"journal": "Journal of Tests", "authors": [author or ""]})
        if state:
            self.db.update_item_stage(item_id, state, state=state, verified=True)
        return job_id, item_id

    def item_row(self, item_id) -> dict:
        row = self.db._conn.execute(
            "SELECT stage, state, error_code FROM job_items WHERE id = ?",
            (item_id,)).fetchone()
        return dict(row)

    def release_db(self) -> None:
        """CLI 会在同一便携根上再开一个连接；同进程持锁会撞 E_DB_LOCKED。"""
        if self.db is not None:
            self.db.close()
            self.db = None


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class UnresolvedManifest(Base):
    def test_excludes_success_only_when_a_file_really_exists(self):
        job_id, archived_item = self.job_with("10.1016/archived.1", title="Archived",
                                              author="Zhang", year=2020, state="SUCCESS")
        _, ghost_item = self.job_with("10.1016/ghost.2", title="Ghost", author="Li",
                                      year=2021, state="SUCCESS", job_id=job_id)
        _, failed_item = self.job_with("10.1002/failed.3", title="Failed", author="Wu",
                                       year=2019, job_id=job_id)
        self.db.update_item_stage(failed_item, "FAILED", state="FAILED",
                                  error_code="E_HTTP_403")

        # 第一个条目真有文件落盘；第二个状态写着 SUCCESS 但盘上没有字节。
        kept = self.lib_a / "Zhang - 2020 - Archived.pdf"
        kept.write_bytes(b"%PDF-1.4\nreal body\n%%EOF\n")
        work = self.db.get_work_by_doi("10.1016/archived.1")
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=kept.name,
                                      size_bytes=kept.stat().st_size, sha256="0" * 64)
        self.db.link_work_file(work["id"], file_id, "lib-a", is_primary=True)

        out = self.base / "manifest.json"
        summary = export_unresolved_manifest(self.db, job_id, out)
        payload = json.loads(out.read_text(encoding="utf-8"))

        dois = [item["doi"] for item in payload["items"]]
        # V3.0-P4 起清单按 (执行顺序, 出版商, DOI) 稳定排序：wiley 排在 elsevier 之前。
        self.assertEqual(dois, ["10.1002/failed.3", "10.1016/ghost.2"])
        self.assertEqual(payload["publisher_groups"],
                         [{"publisher_hint": "wiley", "count": 1, "tier": "human_likely"},
                          {"publisher_hint": "elsevier", "count": 1, "tier": "human_likely"}])
        self.assertEqual(summary["success_rows"], 1)
        self.assertEqual(summary["unresolved_count"], 2)
        self.assertEqual(payload["schema"], MANIFEST_SCHEMA)
        self.assertEqual(payload["job_id"], job_id)

    def test_item_payload_carries_what_stage3_needs(self):
        job_id, _ = self.job_with("10.1038/nature12373", title="A Nature Paper",
                                  author="Doe", year=2015)
        out = self.base / "manifest.json"
        export_unresolved_manifest(self.db, job_id, out)
        item = json.loads(out.read_text(encoding="utf-8"))["items"][0]

        self.assertEqual(item["doi"], "10.1038/nature12373")
        self.assertEqual(item["landing_url"], "https://doi.org/10.1038/nature12373")
        self.assertEqual(item["publisher_hint"], "nature")
        self.assertEqual(item["title"], "A Nature Paper")
        self.assertEqual(item["first_author_family"], "Doe")
        self.assertEqual(item["year"], 2015)
        self.assertEqual(item["journal"], "Journal of Tests")
        self.assertEqual(item["suggested_filename"], "10.1038__nature12373.pdf")
        self.assertEqual(item["state"], "PENDING")

    def test_manifest_has_no_secret_bearing_fields(self):
        job_id, _ = self.job_with("10.1007/s00134", title="Springer Thing",
                                  author="Roe", year=2018)
        out = self.base / "manifest.json"
        export_unresolved_manifest(self.db, job_id, out)
        blob = out.read_text(encoding="utf-8").lower()
        for banned in ("token", "api_key", "apikey", "password", "secret", "e-mail"):
            self.assertNotIn(banned, blob)


class JobSelector(Base):
    def test_latest_picks_the_newest_job(self):
        first, _ = self.job_with("10.1234/first")
        second, _ = self.job_with("10.1234/second")
        self.assertEqual(self.db.get_latest_job_id(), second)
        self.assertNotEqual(first, second)

    def test_latest_can_be_scoped_by_library(self):
        self.job_with("10.1234/in-a", library_id="lib-a")
        only_b, _ = self.job_with("10.1234/in-b", library_id="lib-b")
        self.assertEqual(self.db.get_latest_job_id("lib-b"), only_b)

    def test_empty_database_has_no_latest(self):
        self.assertIsNone(self.db.get_latest_job_id())
        self.assertIsNone(self.db.get_latest_job_id("lib-a"))

    def test_cli_rejects_a_non_numeric_selector(self):
        with self.assertRaises(cli.UsageError) as raised:
            cli._resolve_job_selector(self.db, "newest-but-not-latest")
        self.assertEqual(raised.exception.code, "E_JOB_SELECTOR")

    def test_cli_reports_missing_job_for_latest(self):
        with self.assertRaises(cli.UsageError) as raised:
            cli._resolve_job_selector(self.db, "latest")
        self.assertEqual(raised.exception.code, "E_JOB_MISSING")


class ExportCli(Base):
    def invoke(self, argv):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(list(argv))
        return code, json.loads(stream.getvalue())

    def test_export_unresolved_via_latest(self):
        job_id, _ = self.job_with("10.1016/cli.1", title="Cli Thing", author="Mao", year=2020)
        out = self.base / "cli-manifest.json"
        self.release_db()
        code, payload = self.invoke(["export", "--portable-root", str(self.paths.root),
                                     "--job", "latest", "--format", "unresolved",
                                     "--output", str(out), "--json"])
        self.assertEqual(code, 0, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["job_id"], job_id)
        self.assertEqual(payload["unresolved_count"], 1)
        self.assertTrue(out.is_file())

    def test_export_still_accepts_a_numeric_job(self):
        job_id, _ = self.job_with("10.1016/cli.2", title="Numeric Job")
        out = self.base / "report.json"
        self.release_db()
        code, payload = self.invoke(["export", "--portable-root", str(self.paths.root),
                                     "--job", str(job_id), "--format", "json",
                                     "--output", str(out), "--json"])
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["rows"], 1)

    def test_bad_selector_fails_cleanly(self):
        self.release_db()
        code, payload = self.invoke(["export", "--portable-root", str(self.paths.root),
                                     "--job", "nope", "--format", "unresolved",
                                     "--output", str(self.base / "x.json"), "--json"])
        self.assertEqual(code, 3)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "E_JOB_SELECTOR")


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class PrimaryLinkRegression(Base):
    """改动 1：works 行不再代表"库里已有字节"。"""

    def test_metadata_only_work_row_still_archives_as_primary(self):
        # 模拟 V2.10 之后的状态：发现阶段先写了 works，但还没有任何文件。
        self.db.upsert_work(doi="10.1234/alpha", title="Alpha", first_author_family="Zhang",
                            year=2020)
        pdf = make_pdf(self.base / "alpha.pdf",
                       ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])
        target = WorkTarget(doi="10.1234/alpha", title="Alpha", first_author_family="Zhang",
                            year=2020)
        outcome = validate_candidate(pdf, target)
        self.assertEqual(outcome.decision, "VERIFIED", outcome.as_dict())
        result = archive_verified(self.db, pdf, outcome, target, "lib-a")

        links = self.db.list_work_files(work_id=result["work_id"], library_id="lib-a")
        self.assertEqual(len(links), 1)
        self.assertTrue(links[0]["is_primary"], links[0])

    def test_link_in_another_library_does_not_suppress_primary(self):
        # 旧判定用"works 行存在"当"本库已有字节"，跨库场景会把 lib-a 的首份文件
        # 错标成非 primary。现在的判定只看本库的文件链接。
        target = WorkTarget(doi="10.1234/alpha", title="Alpha", first_author_family="Zhang",
                            year=2020)
        first = make_pdf(self.base / "one.pdf",
                         ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])
        second = make_pdf(self.base / "two.pdf",
                          ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])
        for pdf, library in ((first, "lib-b"), (second, "lib-a")):
            outcome = validate_candidate(pdf, target)
            self.assertEqual(outcome.decision, "VERIFIED", outcome.as_dict())
            archive_verified(self.db, pdf, outcome, target, library)

        links_a = self.db.list_work_files(library_id="lib-a")
        self.assertEqual(len(links_a), 1)
        self.assertTrue(links_a[0]["is_primary"], links_a[0])
        self.assertEqual(len(self.db.list_work_files(library_id="lib-b")), 1)
        self.assertEqual(len(self.db.list_work_files()), 2)


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class MetadataPersistence(Base):
    """改动 1：发现阶段把书目元数据写进 works，且绝不写文件行。"""

    class Record:
        def __init__(self, **kwargs):
            self.doi = kwargs.get("doi")
            self.title = kwargs.get("title", "")
            self.first_author_family = kwargs.get("first_author_family")
            self.authors = kwargs.get("authors", ())
            self.year = kwargs.get("year")
            self.kind = kwargs.get("kind", "ARTICLE")
            self.isbn = kwargs.get("isbn", "")
            self.edition = kwargs.get("edition", "")
            self.journal = kwargs.get("journal", "")
            self.volume = kwargs.get("volume", "")
            self.pages = kwargs.get("pages", "")
            self.confirmation_status = kwargs.get("confirmation_status", "confirmed")
            self.decided_by = kwargs.get("decided_by", "crossref")
            self.source = kwargs.get("source", "discovery")
            self.tier = kwargs.get("tier", "A")
            self.raw_citation = kwargs.get("raw_citation", "")

    def test_writes_works_without_touching_files(self):
        work_id = _persist_work_metadata(self.db, self.Record(
            doi="10.1016/j.gep.2020.119064", title="A Persisted Title",
            first_author_family="Zhang", year=2020, journal="Gene Expression"))
        self.assertIsNotNone(work_id)

        work = self.db.get_work_by_doi("10.1016/j.gep.2020.119064")
        self.assertIsNotNone(work)
        self.assertEqual(work["title"], "A Persisted Title")
        self.assertEqual(work["first_author_family"], "Zhang")
        bib = json.loads(work["bib_json"])
        self.assertEqual(bib["year"], 2020)
        self.assertEqual(bib["journal"], "Gene Expression")
        self.assertEqual(bib["metadata_source"], "bib_record")
        # 关键边界：元数据持久化不产生任何文件行。
        self.assertEqual(self.db.list_work_files(work_id=work_id), [])

    def test_no_doi_means_no_row(self):
        self.assertIsNone(_persist_work_metadata(self.db, self.Record(title="No DOI")))
        self.assertEqual(self.db._conn.execute("SELECT COUNT(*) FROM works").fetchone()[0], 0)

    def test_empty_identity_is_not_persisted(self):
        self.assertIsNone(_persist_work_metadata(self.db, self.Record(doi="10.1234/empty")))
        self.assertIsNone(self.db.get_work_by_doi("10.1234/empty"))

    def test_failure_is_swallowed(self):
        record = self.Record(doi="10.1234/boom")
        record.title = None

        class Exploding:
            doi = "10.1234/boom"

            @property
            def title(self):
                raise RuntimeError("boom")

        self.assertIsNone(_persist_work_metadata(self.db, Exploding()))


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class BatchImport(Base):
    def staging(self) -> Path:
        folder = self.base / "staging"
        folder.mkdir(exist_ok=True)
        return folder

    def test_filename_match_archives_and_closes_the_item(self):
        job_id, item_id = self.job_with("10.1234/alpha", title="Alpha Wonder",
                                        author="Zhang", year=2020)
        folder = self.staging()
        make_pdf(folder / suggested_staging_filename("10.1234/alpha"),
                 ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])

        result = import_manual_directory(self.db, folder, "lib-a", job_id=job_id)
        entry = result["items"][0]
        self.assertEqual(entry["status"], "SUCCESS", entry)
        # 文件名与内嵌 DOI 都指向同一条，按"文件名优先"记功。
        self.assertEqual(entry["matched_by"], "filename")
        self.assertEqual(result["imported"], 1)

        row = self.item_row(item_id)
        self.assertEqual(row["state"], "SUCCESS")
        self.assertEqual(row["stage"], "SUCCESS")
        self.assertTrue((self.lib_a / entry["rel_path"]).is_file())

    def test_embedded_doi_match_beats_a_meaningless_filename(self):
        job_id, _ = self.job_with("10.1234/alpha", title="Alpha Wonder",
                                  author="Zhang", year=2020)
        folder = self.staging()
        make_pdf(folder / "downloaded (3).pdf",
                 ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])

        result = import_manual_directory(self.db, folder, "lib-a", job_id=job_id)
        entry = result["items"][0]
        self.assertEqual(entry["status"], "SUCCESS", entry)
        self.assertEqual(entry["matched_by"], "pdf_doi")

    def test_composite_evidence_match(self):
        job_id, _ = self.job_with("10.1234/carbon", title="Deep Learning For Atoms",
                                  author="Zhang", year=2020)
        folder = self.staging()
        # 既没有 DOI，文件名也毫无意义——只能靠标题 + 作者 + 年份认领。
        make_pdf(folder / "scan_0001.pdf",
                 ["Deep Learning For Atoms", "Zhang Wei", "2020", "Body"])

        result = import_manual_directory(self.db, folder, "lib-a", job_id=job_id)
        entry = result["items"][0]
        self.assertEqual(entry["status"], "SUCCESS", entry)
        self.assertEqual(entry["matched_by"], "composite_evidence")

    def test_unmatched_file_is_left_alone(self):
        job_id, item_id = self.job_with("10.1234/alpha", title="Alpha Wonder",
                                        author="Zhang", year=2020)
        folder = self.staging()
        source = make_pdf(folder / "unknown.pdf",
                           ["Quantum Chromodynamics In Cuprates", "Nobody Here", "1999"])

        result = import_manual_directory(self.db, folder, "lib-a", job_id=job_id)
        entry = result["items"][0]
        self.assertEqual(entry["status"], "UNMATCHED", entry)
        self.assertEqual(entry["error_code"], "E_NO_CANDIDATE")
        self.assertTrue(source.is_file())
        self.assertEqual(self.item_row(item_id)["state"], "PENDING")

    def test_ambiguous_match_is_refused(self):
        job_id, _ = self.job_with("10.1234/twin-a", title="The Same Exact Title",
                                  author="Zhang", year=2020)
        self.db.add_job_item(job_id, "10.1234/twin-b", "discovery")
        self.db.upsert_work(doi="10.1234/twin-b", title="The Same Exact Title",
                            first_author_family="Zhang", year=2020)
        folder = self.staging()
        make_pdf(folder / "twin.pdf", ["The Same Exact Title", "Zhang Wei", "2020", "Body"])

        result = import_manual_directory(self.db, folder, "lib-a", job_id=job_id)
        entry = result["items"][0]
        self.assertEqual(entry["status"], "AMBIGUOUS", entry)
        self.assertEqual(entry["error_code"], "E_AMBIGUOUS_MATCH")
        self.assertIn("10.1234/twin-a", entry["detail"])

    def test_single_page_preview_is_rejected_by_default(self):
        job_id, item_id = self.job_with("10.1234/preview", title="Preview Only",
                                        author="Zhang", year=2020)
        folder = self.staging()
        make_pdf(folder / suggested_staging_filename("10.1234/preview"),
                 ["Preview Only", "doi:10.1234/preview", "Zhang Wei", "2020"], pages=1)

        result = import_manual_directory(self.db, folder, "lib-a", job_id=job_id)
        entry = result["items"][0]
        self.assertEqual(entry["status"], "SINGLE_PAGE_PREVIEW", entry)
        # 拒收绝不推进状态：条目仍停在被作业留下的 PENDING。
        self.assertEqual(self.item_row(item_id)["state"], "PENDING")

    def test_single_page_can_be_allowed_explicitly(self):
        job_id, _ = self.job_with("10.1234/letter", title="A One Page Letter",
                                  author="Zhang", year=2020)
        folder = self.staging()
        make_pdf(folder / suggested_staging_filename("10.1234/letter"),
                 ["A One Page Letter", "doi:10.1234/letter", "Zhang Wei", "2020"], pages=1)

        result = import_manual_directory(self.db, folder, "lib-a", job_id=job_id,
                                         allow_single_page=True)
        self.assertEqual(result["items"][0]["status"], "SUCCESS", result["items"][0])

    def test_damaged_existing_file_needs_approval_and_is_not_overwritten(self):
        job_id, _ = self.job_with("10.1234/alpha", title="Alpha Wonder",
                                  author="Zhang", year=2020)
        folder = self.staging()
        first = make_pdf(folder / suggested_staging_filename("10.1234/alpha"),
                         ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])
        result = import_manual_directory(self.db, folder, "lib-a", job_id=job_id)
        self.assertEqual(result["items"][0]["status"], "SUCCESS", result["items"][0])
        archived = self.lib_a / result["items"][0]["rel_path"]

        # 把已归档文件弄坏，再来一份同 DOI 的候选：必须走审批，不能覆盖。
        archived.write_bytes(b"%PDF-1.4\nbroken body\n%%EOF\n")
        make_pdf(folder / "second-try.pdf",
                 ["doi:10.1234/alpha", "Zhang Wei", "2020", "Fresh body"])
        again = import_manual_directory(self.db, folder, "lib-a", job_id=job_id)

        entry = [item for item in again["items"] if item["file"] == "second-try.pdf"][0]
        self.assertEqual(entry["status"], "NEED_APPROVAL", entry)
        self.assertEqual(entry["error_code"], "E_EXISTING_DAMAGED")
        self.assertEqual(archived.read_bytes(), b"%PDF-1.4\nbroken body\n%%EOF\n")

    def test_healthy_existing_file_marks_the_item_success_existing(self):
        job_id, item_id = self.job_with("10.1234/alpha", title="Alpha Wonder",
                                        author="Zhang", year=2020)
        folder = self.staging()
        make_pdf(folder / suggested_staging_filename("10.1234/alpha"),
                 ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])
        self.db.update_item_stage(item_id, "NEED_REVIEW", error_code="E_NEED_REVIEW")
        import_manual_directory(self.db, folder, "lib-a", job_id=job_id)

        make_pdf(folder / "again.pdf",
                 ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body duplicate"])
        again = import_manual_directory(self.db, folder, "lib-a", job_id=job_id)
        entry = [item for item in again["items"] if item["file"] == "again.pdf"][0]
        self.assertEqual(entry["status"], "ALREADY_ARCHIVED", entry)
        row = self.item_row(item_id)
        self.assertEqual(row["state"], "SUCCESS")
        self.assertEqual(row["stage"], "SUCCESS_EXISTING")

    def test_move_processed_only_moves_successes(self):
        job_id, _ = self.job_with("10.1234/alpha", title="Alpha Wonder",
                                  author="Zhang", year=2020)
        folder = self.staging()
        good = make_pdf(folder / suggested_staging_filename("10.1234/alpha"),
                        ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])
        bad = make_pdf(folder / "junk.pdf", ["Nothing To Do With The Catalogue Here"])

        result = import_manual_directory(self.db, folder, "lib-a", job_id=job_id,
                                         move_processed=True)
        self.assertEqual(result["imported"], 1)
        self.assertFalse(good.exists())
        self.assertTrue((folder / PROCESSED_DIRNAME / good.name).is_file())
        self.assertTrue(bad.exists())
        self.assertEqual(len(result["moved"]), 1)

        # 搬走的文件不会被下一轮重新扫到（扫描只看顶层）。
        again = import_manual_directory(self.db, folder, "lib-a", job_id=job_id,
                                        move_processed=True)
        self.assertEqual(again["scanned"], 1)

    def test_manifest_supplies_the_catalogue(self):
        job_id, item_id = self.job_with("10.1038/nature12373", title="A Nature Paper",
                                        author="Doe", year=2015)
        manifest = self.base / "manifest.json"
        export_unresolved_manifest(self.db, job_id, manifest)

        folder = self.staging()
        make_pdf(folder / suggested_staging_filename("10.1038/nature12373"),
                 ["doi:10.1038/nature12373", "Doe Jane", "2015", "Body"])

        result = import_manual_directory(self.db, folder, "lib-a", manifest_path=manifest)
        entry = result["items"][0]
        self.assertEqual(entry["status"], "SUCCESS", entry)
        self.assertEqual(entry["doi"], "10.1038/nature12373")
        # job_item_id 来自清单，因此条目被正常推进到终态。
        self.assertEqual(self.item_row(item_id)["state"], "SUCCESS")

    def test_manifest_schema_is_enforced(self):
        bad = self.base / "wrong.json"
        bad.write_text(json.dumps({"schema": "lm.something_else.v9", "items": []}),
                       encoding="utf-8")
        with self.assertRaises(ArchiveError) as raised:
            import_manual_directory(self.db, self.staging(), "lib-a", manifest_path=bad)
        self.assertEqual(raised.exception.code, "E_MANIFEST_SCHEMA")

    def test_missing_staging_directory_is_reported(self):
        with self.assertRaises(ArchiveError) as raised:
            import_manual_directory(self.db, self.base / "nope", "lib-a")
        self.assertEqual(raised.exception.code, "E_STAGING_DIR")

    def test_empty_staging_directory_is_a_clean_noop(self):
        result = import_manual_directory(self.db, self.staging(), "lib-a")
        self.assertEqual(result["scanned"], 0)
        self.assertEqual(result["imported"], 0)
        self.assertEqual(result["items"], [])

    def test_latest_job_catalogue_via_cli_directory_mode(self):
        job_id, _ = self.job_with("10.1016/cli.9", title="Cli Batch Thing",
                                  author="Mao", year=2020)
        folder = self.staging()
        make_pdf(folder / suggested_staging_filename("10.1016/cli.9"),
                 ["doi:10.1016/cli.9", "Mao Zedong", "2020", "Body"])

        stream = io.StringIO()
        self.release_db()
        with contextlib.redirect_stdout(stream):
            code = cli.main(["manual-import", "--portable-root", str(self.paths.root),
                             "--library", "lib-a", "--dir", str(folder),
                             "--job", "latest", "--json"])
        payload = json.loads(stream.getvalue())
        self.assertEqual(code, 0, payload)
        self.assertEqual(payload["imported"], 1)
        self.assertEqual(payload["job_id"], job_id)


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class SingleFileEntry(Base):
    def test_reject_single_page_flag(self):
        target = WorkTarget(doi="10.1234/preview", title="Preview Only",
                            first_author_family="Zhang", year=2020)
        pdf = make_pdf(self.base / "one-page.pdf",
                       ["Preview Only", "doi:10.1234/preview", "Zhang Wei", "2020"],
                       pages=1)
        with self.assertRaises(ArchiveError) as raised:
            import_manual_pdf(self.db, pdf, target, "lib-a", reject_single_page=True)
        self.assertEqual(raised.exception.code, "E_SINGLE_PAGE_PREVIEW")

    def test_reject_flag_is_off_by_default(self):
        target = WorkTarget(doi="10.1234/preview", title="Preview Only",
                            first_author_family="Zhang", year=2020)
        pdf = make_pdf(self.base / "one-page.pdf",
                       ["Preview Only", "doi:10.1234/preview", "Zhang Wei", "2020"],
                       pages=1)
        result = import_manual_pdf(self.db, pdf, target, "lib-a")
        self.assertTrue(result["rel_path"].endswith(".pdf"))

    def test_technical_gate_still_runs(self):
        broken = self.base / "broken.pdf"
        broken.write_bytes(b"%PDF-1.4\nbroken\n%%EOF\n")
        self.assertEqual(validate_pdf_technical(broken).status, "INVALID_PDF")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
