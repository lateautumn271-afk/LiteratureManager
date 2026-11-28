"""V2-T2：统一流水线、全库短路、元数据权威顺序、破坏性硬闸与 CLI（纯离线）。

全部网络交互都指向测试自己起的 ``127.0.0.1`` 服务；没有任何真实外网请求。
PDF 由 pymupdf 现场合成，用完即随临时目录销毁，不入库。
"""

import contextlib
import io
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import unittest

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from litman import cli  # noqa: E402
from litman.acquisition.downloader import StreamDownloader  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    GenericOpenPDFAdapter,
    SourceChain,
    SourceResult,
)
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.archive import archive_verified  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery import BibRecord, doi_storage, load_bib_batch, save_bib_batch  # noqa: E402
from litman.discovery.bib_record import BATCH_SCHEMA  # noqa: E402
from litman.pipeline import (  # noqa: E402
    execute_bib_records,
    resolve_work_target,
    run_discovery,
    run_pipeline,
)
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.validation import WorkTarget, validate_candidate  # noqa: E402
from litman.validation.pdf_tech import sha256_of  # noqa: E402

DOI_ALPHA = "10.1234/alpha"
DOI_BETA = "10.1234/beta"
DOI_GAMMA = "10.1234/gamma"
DOI_DELTA = "10.1234/delta"


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def make_pdf(path, lines, metadata=None):
    """合成一份带文本层（可选内嵌元数据）的 PDF。"""
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 18
    if metadata:
        doc.set_metadata(metadata)
    doc.save(str(path))
    doc.close()
    return Path(path)


def _wrap(text, width):
    lines, current = [], ""
    for word in text.split():
        if len(current) + len(word) + 1 > width and current:
            lines.append(current)
            current = word
        else:
            current = ("%s %s" % (current, word)).strip()
    if current:
        lines.append(current)
    return lines


def make_reference_pdf(path, entries, heading="References"):
    """合成一份带"参考文献区"的 PDF，供 PDF→条目 链路使用（同 DOFE 夹具口径）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 60.0
    page.insert_text((40, y), heading, fontsize=11, fontname="helv")
    y += 26
    for item in entries:
        for index, line in enumerate(_wrap(item, 90)):
            page.insert_text((40 if index == 0 else 48, y), line, fontsize=9, fontname="helv")
            y += 12
        y += 4
    doc.save(str(path))
    doc.close()
    return Path(path)


class _PdfHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音
        pass

    def do_GET(self):
        cfg = self.server.cfg
        cfg["hits"].append(self.path)
        body = cfg["body"]
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalPdfServer:
    """只监听 127.0.0.1 的 PDF 下载服务，并记录被请求次数。"""

    def __init__(self, body: bytes):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _PdfHandler)
        self.server.cfg = {"body": body, "hits": []}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        return "http://127.0.0.1:%d/paper.pdf" % self.server.server_address[1]

    @property
    def hits(self) -> int:
        return len(self.server.cfg["hits"])

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class StubChain:
    """把同一个本地 URL 交给任意 DOI 的检索链替身（不联网）。"""

    def __init__(self, url: str):
        self.url = url
        self.calls = []

    def lookup(self, doi, *, target="A", batch_id=None, item_id="0"):
        self.calls.append(doi)
        return SourceResult("stub", "CANDIDATES",
                            [Candidate("stub", self.url, doi=doi, note="direct")])


class FakeDiscoveryClient:
    """DOFE `ApiClient` 的最小替身：只按 DOI 返回一条注册机构记录。"""

    source_flags = {"europepmc": False, "openalex": False,
                    "semantic_scholar": False, "llm": False}
    counts = {"network": 0, "cache": 0, "success": 0}

    def __init__(self, table):
        self.table = {str(k).casefold(): v for k, v in table.items()}
        self.saved = 0

    def lookup_doi(self, doi):
        row = self.table.get(str(doi).casefold())
        return [dict(row)] if row else []

    def save(self):
        self.saved += 1


class _Base(unittest.TestCase):
    """临时便携根 + 两个学科库 + 一个库连接；结束还原 DOFE 全局绑定。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib_a = self.base / "lib-a"
        self.lib_b = self.base / "lib-b"
        self.lib_a.mkdir()
        self.lib_b.mkdir()

        saved_root = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved_root))

        self.db = Database(self.paths.root)
        self.addCleanup(self._close_db)
        self.db.register_library("lib-a", "A", str(self.lib_a))
        self.db.register_library("lib-b", "B", str(self.lib_b))
        self.config = PortableConfig()

    def _close_db(self):
        db = getattr(self, "db", None)
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass
            self.db = None

    # -- helpers -----------------------------------------------------------
    def candidate_pdf(self, name="candidate.pdf", doi=DOI_ALPHA, author="Smith",
                      year=2020, title="Chromatin assembly pathways in dividing cells",
                      metadata=None):
        lines = ["doi:%s" % doi, "%s Wei" % author, str(year), title]
        return make_pdf(self.base / name, lines, metadata)

    def seed_verified(self, library_id, library_root, pdf_path, *, doi, author="Smith",
                      year=2020, title="Chromatin assembly pathways in dividing cells"):
        target = WorkTarget(doi=doi, title=title, first_author_family=author, year=year)
        outcome = validate_candidate(pdf_path, target)
        self.assertEqual(outcome.decision, "VERIFIED", outcome.as_dict())
        return archive_verified(self.db, pdf_path, outcome, target, library_id)

    def seed_damaged(self, *, doi, name="damaged.pdf"):
        """登记一条"记录在册但哈希已漂移"的文件（文件放在目标库内）。"""
        path = make_pdf(self.lib_a / name,
                        ["doi:%s" % doi, "Smith Wei", "2020", "Damaged copy kept on disk"])
        rel = str(path.relative_to(self.lib_a)).replace(os.sep, "/")
        work = self.db.upsert_work(doi=doi, title="Damaged copy",
                                   first_author_family="Smith", year=2020)
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=rel,
                                      size_bytes=path.stat().st_size,
                                      sha256="0" * 64, tech_state="OK")
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)
        return path

    def write_batch(self, records, name="batch.json"):
        path = self.base / name
        save_bib_batch(records, path)
        return path

    def confirmed(self, doi, *, author="Smith", year=2020,
                  title="Chromatin assembly pathways in dividing cells", source="crossref"):
        return BibRecord(doi=doi, title=title, first_author_family=author,
                         authors=("%s, Wei" % author,), year=year,
                         confirmation_status="confirmed", decided_by="auto",
                         source=source, tier="A")


# --------------------------------------------------------------------------- #
# 1. ADR-0002：元数据权威顺序
# --------------------------------------------------------------------------- #
class MetadataPrecedenceTests(unittest.TestCase):
    """A-32 回归：PDF 内嵌 author="River Valley" 绝不允许污染作者字段。"""

    def test_bib_record_author_beats_pdf_typesetter(self):
        record = BibRecord(doi=DOI_ALPHA, title="Chromatin assembly pathways in dividing cells",
                           first_author_family="Smith", authors=("Smith, John",), year=2020,
                           confirmation_status="confirmed", decided_by="auto",
                           source="crossref", tier="A")
        target, bib = resolve_work_target(record, pdf_metadata={
            "author": "River Valley", "title": "Some layout title"})
        self.assertEqual(target.first_author_family, "Smith")
        self.assertEqual(bib["metadata_source"], "bib_record")
        self.assertNotIn("River", target.first_author_family)

    def test_missing_fields_fall_back_to_pdf_once_only(self):
        record = BibRecord(doi=DOI_ALPHA, confirmation_status="confirmed", tier="A")
        target, bib = resolve_work_target(record, pdf_metadata={
            "title": "Gamma phase separation", "author": "Li, Wei"})
        self.assertEqual(target.title, "Gamma phase separation")
        self.assertEqual(target.first_author_family, "Li")
        self.assertEqual(bib["metadata_source"], "pdf_fallback")

    def test_no_author_anywhere_stays_none(self):
        record = BibRecord(doi=DOI_ALPHA, title="Anon work", confirmation_status="confirmed")
        target, bib = resolve_work_target(record, pdf_metadata={"title": "Anon work"})
        self.assertIsNone(target.first_author_family)
        self.assertNotIn("unknown", json.dumps(bib, ensure_ascii=False).casefold())


# --------------------------------------------------------------------------- #
# 2. 书目溯源合并（ADR-0002 的落库侧）
# --------------------------------------------------------------------------- #
class WorkBibMergeTests(_Base):
    def test_merge_keeps_earlier_provenance_and_existing_isbn(self):
        work = self.db.upsert_work(
            doi=DOI_ALPHA, title="Alpha", first_author_family="Smith",
            isbn="9780306406157", year=2020,
            bib={"authors": ["Smith, J"], "journal": "J Test Biol", "tier": "A",
                 "metadata_source": "bib_record", "decided_by": "auto"})
        again = self.db.upsert_work(doi=DOI_ALPHA, bib={"volume": "12", "pages": "101-110",
                                                        "tier": ""})
        self.assertEqual(work, again, "同一 DOI 仍然只有一条 works 记录")

        row = self.db.get_work_by_doi(DOI_ALPHA)
        bib = json.loads(row["bib_json"])
        self.assertEqual(bib["journal"], "J Test Biol", "后续空更新不得抹掉刊名")
        self.assertEqual(bib["authors"], ["Smith, J"])
        self.assertEqual(bib["decided_by"], "auto")
        self.assertEqual(bib["tier"], "A", "空串不得覆盖已有 tier")
        self.assertEqual(bib["volume"], "12")
        self.assertEqual(bib["year"], 2020, "year 缺失时保留原值")
        self.assertEqual(row["isbn"], "9780306406157", "已有非空 isbn 不得被覆盖")

    def test_empty_isbn_can_be_filled_later(self):
        self.db.upsert_work(doi=DOI_BETA, title="Beta", year=2021)
        self.db.upsert_work(doi=DOI_BETA, isbn="9783161484100", bib={"pages": "1-10"})
        row = self.db.get_work_by_doi(DOI_BETA)
        self.assertEqual(row["isbn"], "9783161484100")
        self.assertEqual(json.loads(row["bib_json"])["pages"], "1-10")


# --------------------------------------------------------------------------- #
# 3. 两段式：停在确认门、再接力
# --------------------------------------------------------------------------- #
@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class TwoStageTests(_Base):
    def _citation_input(self):
        path = self.base / "refs.txt"
        path.write_text(
            "Smith J, Brown K. Chromatin assembly pathways in dividing cells. "
            "J Test Biol. 2020;12(3):101-110. doi:%s\n" % DOI_ALPHA, encoding="utf-8")
        return path

    def _fake_client(self):
        return FakeDiscoveryClient({DOI_ALPHA: {
            "doi": DOI_ALPHA,
            "title": "Chromatin assembly pathways in dividing cells",
            "year": 2020,
            "authors": ["Smith J", "Brown K"],
            "kind": "journal-article",
            "venue": "J Test Biol",
            "volume": "12",
            "page": "101-110",
            "source": "fake-crossref",
        }})

    def test_two_stage_pauses_then_resumes_with_batch(self):
        served = self.candidate_pdf()
        with LocalPdfServer(served.read_bytes()) as server:
            chain = StubChain(server.url)
            batch = self.base / "stage1.json"

            first = run_pipeline(self._citation_input(), library_id="lib-a", db=self.db,
                                 paths=self.paths, config=self.config, mode="two-stage",
                                 batch_output=batch, api_client=self._fake_client())

            self.assertEqual(first.stage, "AWAITING_CONFIRMATION")
            self.assertEqual(list(self.lib_a.rglob("*.pdf")), [], "阶段一不得写入目标库")
            self.assertEqual(server.hits, 0, "阶段一不得发出下载请求")
            self.assertTrue(batch.is_file())
            self.assertEqual(json.loads(batch.read_text(encoding="utf-8"))["schema"],
                             BATCH_SCHEMA)
            records = load_bib_batch(batch)
            self.assertEqual(len(records), 1)
            self.assertTrue(records[0].is_confirmed)
            self.assertEqual(records[0].doi, DOI_ALPHA)
            self.assertEqual(records[0].first_author_family, "Smith")

            second = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="two-stage",
                                  source_chain=chain)

        self.assertEqual(second.stage, "COMPLETED")
        self.assertEqual(second.counts["archived_new"], 1)
        self.assertEqual(server.hits, 1)
        archived = list(self.lib_a.rglob("*.pdf"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].parent.name, "Sm")
        self.assertTrue(archived[0].name.startswith("Smith"))

    def test_offline_discovery_stops_before_any_download(self):
        # 参考文献区定位要求"标题后确实跟着成片文献"（≥6 行），所以造 8 条。
        pdf = make_reference_pdf(self.base / "paper.pdf", [
            "Abbott JR, Bell K. Alpha assembly of chromatin domains in dividing cells. J Test Biol 2019; 12: 101-110.",
            "Bianchi M. Beta signalling in the root meristem of Arabidopsis plants. Plant Test 2018; 5: 21-29.",
            "Chen W, Diaz R. Gamma phase separation of nuclear proteins in vitro. Cell Test 2020; 33: 45-58.",
            "Dubois P. Delta folding kinetics of small globular proteins. J Mol Test 2017; 9: 301-312.",
            "Evans T, Frank H. Epsilon transport across lipid membranes. Biophys Test 2021; 44: 7-19.",
            "Fischer L. Zeta potential measurements of colloidal suspensions. Colloid Test 2016; 2: 88-96.",
            "Gupta S, Haas D. Eta pathway reconstruction in engineered strains. Metab Test 2015; 11: 233-241.",
            "Hansen B. Theta rhythm analysis during slow wave sleep. Neuro Test 2014; 7: 55-63.",
        ])
        discovery = run_discovery(pdf, paths=self.paths, config=self.config,
                                  use_grobid=False, offline=True)
        self.assertEqual(discovery.input_kind, "pdf")
        self.assertEqual(len(discovery.records), 8)
        self.assertEqual(discovery.confirmed, [])
        self.assertEqual(len(discovery.review), len(discovery.records))
        self.assertEqual(set(discovery.tier_counts), {"A", "B", "C"})
        self.assertFalse(discovery.llm_summary["applied"])

    def test_doi_list_input_is_confirmed_without_network(self):
        path = self.base / "dois.txt"
        path.write_text("%s\nhttps://doi.org/%s\n" % (DOI_ALPHA, DOI_BETA), encoding="utf-8")
        discovery = run_discovery(path, paths=self.paths, config=self.config, offline=True)
        self.assertEqual(discovery.input_kind, "doi_list")
        self.assertEqual([r.doi for r in discovery.confirmed], [DOI_ALPHA, DOI_BETA])
        self.assertTrue(all(r.decided_by == "direct_doi" for r in discovery.confirmed))
        self.assertTrue(all(r.tier == "DIRECT" for r in discovery.confirmed))


# --------------------------------------------------------------------------- #
# 3. 无人值守 + 全库短路（Q12）
# --------------------------------------------------------------------------- #
@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class UnattendedShortCircuitTests(_Base):
    def test_existing_verified_file_is_short_circuited(self):
        seeded = self.candidate_pdf(name="seed.pdf")
        archived = self.seed_verified("lib-a", self.lib_a, seeded, doi=DOI_ALPHA)
        before = sha256_of(self.lib_a / archived["rel_path"])

        batch = self.write_batch([self.confirmed(DOI_ALPHA)])
        with LocalPdfServer(seeded.read_bytes()) as server:
            result = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="unattended",
                                  source_chain=StubChain(server.url))

        self.assertEqual(result.counts["short_circuited_existing"], 1)
        self.assertEqual(result.counts["archived_new"], 0)
        self.assertEqual(server.hits, 0, "全库已有短路必须零网络请求")
        self.assertEqual(result.items[0]["stage"], "SUCCESS_EXISTING")
        self.assertEqual(sha256_of(self.lib_a / archived["rel_path"]), before)
        self.assertEqual(len(list(self.lib_a.rglob("*.pdf"))), 1)

    def test_cross_library_copy_leaves_source_untouched(self):
        seeded = self.candidate_pdf(name="donor.pdf", doi=DOI_BETA)
        archived = self.seed_verified("lib-b", self.lib_b, seeded, doi=DOI_BETA)
        source_path = self.lib_b / archived["rel_path"]
        before = (sha256_of(source_path), source_path.stat().st_size)

        batch = self.write_batch([self.confirmed(DOI_BETA)])
        with LocalPdfServer(seeded.read_bytes()) as server:
            result = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="unattended",
                                  source_chain=StubChain(server.url))

        self.assertEqual(result.counts["short_circuited_copied"], 1)
        self.assertEqual(server.hits, 0, "跨库复制必须零网络请求")
        self.assertEqual(result.items[0]["stage"], "SUCCESS_COPIED")
        self.assertEqual((sha256_of(source_path), source_path.stat().st_size), before)
        copied = list(self.lib_a.rglob("*.pdf"))
        self.assertEqual(len(copied), 1)
        self.assertEqual(sha256_of(copied[0]), before[0])

    def test_missing_work_is_downloaded_validated_and_archived(self):
        served = self.candidate_pdf(name="gamma.pdf", doi=DOI_GAMMA, author="Li", year=2021,
                                   title="Gamma phase separation of nuclear proteins")
        batch = self.write_batch([self.confirmed(DOI_GAMMA, author="Li", year=2021,
                                                 title="Gamma phase separation of nuclear proteins")])
        with LocalPdfServer(served.read_bytes()) as server:
            result = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="unattended",
                                  source_chain=StubChain(server.url))

        self.assertEqual(result.counts["archived_new"], 1)
        self.assertEqual(server.hits, 1)
        archived = list(self.lib_a.rglob("*.pdf"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].parent.name, "Li")
        row = self.db.get_work_by_doi(DOI_GAMMA)
        self.assertIsNotNone(row)
        bib = json.loads(row["bib_json"])
        self.assertEqual(bib["metadata_source"], "bib_record")
        self.assertEqual(bib["tier"], "A")
        self.assertEqual(bib["discovery_source"], "crossref")

    def test_review_and_not_found_never_reach_download(self):
        served = self.candidate_pdf()
        review = BibRecord(doi=DOI_DELTA, title="Under review", confirmation_status="review")
        missing = BibRecord(doi=None, title="No doi", confirmation_status="not_found")
        batch = self.write_batch([review, missing])
        with LocalPdfServer(served.read_bytes()) as server:
            chain = StubChain(server.url)
            result = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="unattended", source_chain=chain)

        self.assertEqual(server.hits, 0)
        self.assertEqual(chain.calls, [])
        self.assertEqual(result.counts["review"], 1)
        self.assertEqual(result.counts["not_found"], 1)
        self.assertEqual(result.counts["confirmed"], 0)
        self.assertEqual(list(self.lib_a.rglob("*.pdf")), [])

    def test_offline_execution_queues_instead_of_downloading(self):
        batch = self.write_batch([self.confirmed(DOI_ALPHA)])
        served = self.candidate_pdf()
        with LocalPdfServer(served.read_bytes()) as server:
            result = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="unattended", offline=True,
                                  source_chain=StubChain(server.url))

        self.assertEqual(result.counts["queued_offline"], 1)
        self.assertEqual(server.hits, 0)
        self.assertEqual(result.items[0]["stage"], "QUEUED_OFFLINE")


# --------------------------------------------------------------------------- #
# 4. ADR-0003：破坏性操作硬闸
# --------------------------------------------------------------------------- #
@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class DestructionGateTests(_Base):
    def test_damaged_existing_file_is_never_silently_replaced(self):
        old = self.seed_damaged(doi=DOI_ALPHA)
        original_bytes = old.read_bytes()
        self.assertNotEqual(sha256_of(old), "0" * 64, "前提：磁盘字节与登记哈希已漂移")

        served = self.candidate_pdf(name="fresh.pdf", author="Smith", year=2020)
        batch = self.write_batch([self.confirmed(DOI_ALPHA)])
        with LocalPdfServer(served.read_bytes()) as server:
            result = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="unattended",
                                  source_chain=StubChain(server.url))

        self.assertEqual(result.counts["need_approval"], 1)
        self.assertEqual(result.counts["archived_new"], 0)
        self.assertEqual(server.hits, 1, "应取回候选件供审批，而不是直接覆盖")
        self.assertEqual(old.read_bytes(), original_bytes, "原损坏文件必须零改动")
        self.assertEqual(result.items[0]["stage"], "NEED_APPROVAL")
        self.assertNotEqual(result.items[0]["stage"], "SUCCESS")

        plans = result.pending_approval_plans
        self.assertEqual(len(plans), 1)
        plan = plans[0]
        self.assertEqual(plan["library_id"], "lib-a")
        self.assertEqual(plan["old_rel_path"], str(old.relative_to(self.lib_a)).replace(os.sep, "/"))
        self.assertEqual(plan["expected_target_sha256"], sha256_of(old))
        self.assertEqual(len(plan["plan_sha256"]), 64)
        self.assertTrue(Path(plan["candidate_pdf"]).is_file())
        self.assertEqual(plan["plan"]["actions"][0]["op_type"], "REPLACE")
        self.assertEqual(plan["plan"]["actions"][0]["target_path"], str(old))
        # 目标库里只多了审批候选，没有第二份"已归档"PDF。
        self.assertEqual([p for p in self.lib_a.rglob("*.pdf")
                          if ".staging" not in p.parts], [old])

    def test_pending_plan_digest_matches_its_body(self):
        from litman.archive.planner import compute_plan_sha256

        self.seed_damaged(doi=DOI_BETA, name="old2.pdf")
        served = self.candidate_pdf(name="fresh2.pdf", doi=DOI_BETA)
        batch = self.write_batch([self.confirmed(DOI_BETA)])
        with LocalPdfServer(served.read_bytes()) as server:
            result = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="unattended",
                                  source_chain=StubChain(server.url))
        plan = result.pending_approval_plans[0]["plan"]
        self.assertEqual(compute_plan_sha256(plan), plan["plan_sha256"])

    def test_author_missing_goes_to_review_not_success(self):
        """BibRecord 与 PDF 都没有作者时：不生成 Un/，不记 SUCCESS。"""
        served = make_pdf(self.base / "anon.pdf",
                          ["doi:%s" % DOI_DELTA, "2022", "A work with no author at all"],
                          metadata={"title": "A work with no author at all"})
        record = BibRecord(doi=DOI_DELTA, title="A work with no author at all",
                           first_author_family=None, year=2022,
                           confirmation_status="confirmed", decided_by="auto", tier="A")
        batch = self.write_batch([record], name="anon-batch.json")
        with LocalPdfServer(served.read_bytes()) as server:
            result = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="unattended",
                                  source_chain=StubChain(server.url))

        self.assertEqual(result.counts["review"], 1)
        self.assertEqual(result.counts["archived_new"], 0)
        self.assertEqual(result.items[0]["error_code"], "E_AUTHOR_MISSING")
        self.assertEqual(list(self.lib_a.rglob("*.pdf")), [])
        for directory in self.lib_a.rglob("*"):
            if directory.is_dir():
                self.assertNotIn(directory.name, ("Un", "Un_", "Ri"))

    def test_typesetter_author_never_becomes_the_folder(self):
        """A-32：PDF metadata author=River Valley，但记录作者是 Smith。"""
        served = make_pdf(self.base / "rv.pdf",
                          ["doi:%s" % DOI_GAMMA, "Smith Wei", "2020",
                           "Chromatin assembly pathways in dividing cells"],
                          metadata={"author": "River Valley"})
        batch = self.write_batch([self.confirmed(DOI_GAMMA)])
        with LocalPdfServer(served.read_bytes()) as server:
            result = run_pipeline(batch, library_id="lib-a", db=self.db, paths=self.paths,
                                  config=self.config, mode="unattended",
                                  source_chain=StubChain(server.url))

        self.assertEqual(result.counts["archived_new"], 1)
        archived = list(self.lib_a.rglob("*.pdf"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].parent.name, "Sm")
        self.assertTrue(archived[0].name.startswith("Smith"))
        self.assertNotIn("River Valley", str(archived[0]))
        row = self.db.get_work_by_doi(DOI_GAMMA)
        self.assertEqual(row["first_author_family"], "Smith")


# --------------------------------------------------------------------------- #
# 5. CLI 端到端
# --------------------------------------------------------------------------- #
@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class PipelineCliTests(_Base):
    def _run(self, argv):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(argv)
        return code, json.loads(stream.getvalue())

    def test_discover_offline_json_and_batch_output(self):
        source = self.base / "dois.txt"
        source.write_text("%s\n%s\n" % (DOI_ALPHA, DOI_BETA), encoding="utf-8")
        batch = self.base / "discovered.json"
        code, out = self._run(["discover", "--input", str(source),
                               "--portable-root", str(self.paths.root),
                               "--offline", "--output", str(batch), "--json"])
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["input_kind"], "doi_list")
        self.assertEqual(out["confirmed"], 2)
        self.assertEqual(out["batch_path"], str(batch))
        self.assertFalse(out["wrote_library"])
        self.assertTrue(batch.is_file())
        self.assertEqual(len(load_bib_batch(batch)), 2)
        # 零 .doi_finder_data/：便携根与源码树都不许出现。
        self.assertEqual([p for p in self.paths.root.rglob(".doi_finder_data")], [])
        self.assertEqual([p for p in (SOURCE / "src").rglob(".doi_finder_data")], [])

    def test_pipeline_missing_library_returns_invalid(self):
        source = self.base / "dois.txt"
        source.write_text("%s\n" % DOI_ALPHA, encoding="utf-8")
        self._close_db()  # CLI 自己开连接，先释放锁
        code, out = self._run(["pipeline", "--input", str(source), "--library", "nope",
                               "--portable-root", str(self.paths.root),
                               "--offline", "--json"])
        self.assertEqual(code, 3, out)
        self.assertEqual(out["error"], "E_LIBRARY_MISSING")
        self.db = Database(self.paths.root)

    def test_pipeline_missing_input_returns_invalid(self):
        code, out = self._run(["pipeline", "--input", str(self.base / "absent.txt"),
                               "--library", "lib-a",
                               "--portable-root", str(self.paths.root), "--json"])
        self.assertEqual(code, 3, out)
        self.assertEqual(out["error"], "E_INPUT_MISSING")

    def test_pipeline_two_stage_batch_handoff_via_cli(self):
        source = self.base / "refs.txt"
        source.write_text(
            "Smith J, Brown K. Chromatin assembly pathways in dividing cells. "
            "J Test Biol. 2020;12(3):101-110. doi:%s\n" % DOI_ALPHA, encoding="utf-8")
        batch = self.base / "stage1.json"
        self._close_db()
        code, out = self._run(["pipeline", "--input", str(source), "--library", "lib-a",
                               "--portable-root", str(self.paths.root), "--mode", "two-stage",
                               "--offline", "--batch-output", str(batch), "--json"])
        self.assertEqual(code, 0, out)
        self.assertEqual(out["stage"], "AWAITING_CONFIRMATION")
        self.assertEqual(out["counts"]["archived_new"], 0)
        self.assertTrue(batch.is_file())
        self.assertEqual(list(self.lib_a.rglob("*.pdf")), [], "两段式阶段一不得写目标库")
        self.db = Database(self.paths.root)
        records = load_bib_batch(batch)
        self.assertTrue(records)
        # 离线解析没有联网确认，因此批次里都是 review —— 这正是"停在确认门"的含义。
        self.assertTrue(all(not r.is_confirmed for r in records))


# --------------------------------------------------------------------------- #
# 6. 共享代理装配
# --------------------------------------------------------------------------- #
class ProxyWiringTests(_Base):
    def _handlers(self, opener):
        return {type(h).__name__: h for h in opener.handlers}

    def test_stream_downloader_assembles_proxy_opener_only_when_configured(self):
        before = {k: v for k, v in os.environ.items() if "proxy" in k.lower()}
        workspace = TempWorkspace(self.paths, PortableConfig())

        plain = StreamDownloader(workspace, self.db, PortableConfig(), sleep=lambda _s: None)
        self.assertIsNone(plain.proxy_url)
        self.assertIsNone(plain._opener, "没有代理就不该自建 opener")

        proxied_config = PortableConfig(proxy_url="http://127.0.0.1:7890")
        proxied = StreamDownloader(workspace, self.db, proxied_config, sleep=lambda _s: None)
        self.assertEqual(proxied.proxy_url, "http://127.0.0.1:7890")
        handlers = self._handlers(proxied._opener)
        self.assertIn("ProxyHandler", handlers)
        self.assertEqual(handlers["ProxyHandler"].proxies.get("http"), proxied.proxy_url)
        self.assertEqual(handlers["ProxyHandler"].proxies.get("https"), proxied.proxy_url)
        self.assertIn("HTTPSHandler", handlers, "挂代理不得削弱默认 TLS 校验")

        after = {k: v for k, v in os.environ.items() if "proxy" in k.lower()}
        self.assertEqual(before, after, "共享代理不得修改进程环境变量")

    def test_injected_transport_owns_its_own_proxy(self):
        workspace = TempWorkspace(self.paths, PortableConfig())
        config = PortableConfig(proxy_url="http://127.0.0.1:7890")
        downloader = StreamDownloader(workspace, self.db, config, transport=object(),
                                      sleep=lambda _s: None)
        self.assertIsNone(downloader._opener, "transport 已注入时下载器不再自建 opener")

    def test_source_chain_lookup_returns_first_usable_candidate(self):
        chain = SourceChain([GenericOpenPDFAdapter(["https://example.org/a.pdf"])],
                            PortableConfig(), sleep=lambda _s: None,
                            min_interval_seconds=0)
        result = chain.lookup(DOI_ALPHA)
        self.assertTrue(result.ok)
        self.assertEqual(result.source, "generic_open_pdf")
        self.assertEqual(result.candidates[0].doi, DOI_ALPHA)


if __name__ == "__main__":
    unittest.main()
