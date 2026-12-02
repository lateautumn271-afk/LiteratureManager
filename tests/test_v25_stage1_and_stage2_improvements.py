"""V2.5-T1：三栏切栏 / GROBID monogr / 无 GROBID 降级 / Stage-1 并发 / Stage-2 预取与镜像。

覆盖七件事，全部来自 8 学科真实 PDF 实测的根因：

1. 三栏版面切栏（Trends in Genetics 0.87pt 差、Science 19.2% 栏距、7.8pt 栏缝）；
2. GROBID ``<monogr>`` 题名/作者回退 + 题名尾部 arXiv 噪声清理 + journal 不重复；
3. arXiv 编号 → 官方 DataCite DOI（``10.48550/arXiv.<id>``），总数仍限 3 条；
4. 无 GROBID 降级：``make_reference`` 回填字段，题名/tier 口径不变；
5. PDF 条目放行规则：``embedded_dois`` 绝不跳过、降级 B 档放行、题名分 ≥0.70 放行；
6. ``_search_session`` 并发确定性（工作线程只算，``apply`` 回主线程按原序）；
7. Stage-2：批量预取漏条按条回退 + 镜像优先级 ``-1/0/1/2`` + Figshare 补充材料过滤。

HTTP 只连测试自己起的 ``127.0.0.1`` 服务，没有任何真实外网请求。
"""

import os
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    HttpTransport,
    SourceChain,
    SourceResult,
    candidate_priority,
    normalize_candidate_urls,
    rank_candidates,
)
from litman.discovery import DOFE_v6 as dofe  # noqa: E402
from litman.discovery import doi_pdf_source, doi_storage, pdf_grobid, pdf_text, pdf_title  # noqa: E402
from litman.discovery.doi_session import Session  # noqa: E402
from litman.pipeline import execute_bib_records  # noqa: E402
from litman.pipeline import orchestrator  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.db import Database  # noqa: E402

try:  # 复用 v2.3.1 的本地服务夹具，避免再造一套
    from tests.test_v231_openalex_content_and_landing import (  # noqa: E402
        LocalServer,
        json_route,
        make_pdf,
    )
except ImportError:  # pragma: no cover - 直接以 tests 为顶层目录运行时
    from test_v231_openalex_content_and_landing import (  # type: ignore  # noqa: E402
        LocalServer,
        json_route,
        make_pdf,
    )

TEI = "{http://www.tei-c.org/ns/1.0}"


# --------------------------------------------------------------------------- #
# 1. 三栏切栏
# --------------------------------------------------------------------------- #
def three_column_pdf(path, width: float, edges: list, *, per_column: int = 6):
    """合成一份真正的三栏 PDF：每栏若干独立文本块，块左端正好落在 ``edges`` 上。"""
    doc = pymupdf.open()
    page = doc.new_page(width=width, height=800)
    for column, x in enumerate(edges):
        y = 60.0
        for index in range(per_column):
            page.insert_text((x, y), "column %d line %d of body text" % (column, index),
                             fontsize=7)
            y += 11
    doc.save(str(path))
    doc.close()
    return Path(path)


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class ColumnSplitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def test_trends_in_genetics_gap_180_on_602_9_is_three_columns(self):
        """实测回归：180.0 <= 602.9*0.3=180.87 差 0.87pt，旧阈值把整页判成单栏。"""
        pdf = three_column_pdf(self.base / "trends.pdf", 602.9, [36.0, 216.0, 396.0])
        lines = pdf_text.read_lines(pdf)
        self.assertEqual(len({ln.col for ln in lines}), 3, [ln.text for ln in lines][:3])

    def test_science_gap_114_on_593_is_three_columns(self):
        """Science 三栏：栏距 114pt = 19.2% 页宽，旧门槛（25%/30%）完全漏检。"""
        pdf = three_column_pdf(self.base / "science.pdf", 593.0, [36.0, 150.0, 264.0])
        lines = pdf_text.read_lines(pdf)
        self.assertEqual(len({ln.col for ln in lines}), 3)

    def test_hanging_indent_20pt_is_not_a_new_column(self):
        """单栏 + 20pt 悬挂缩进不能被当成两栏（新阈值必须仍能排除缩进）。"""
        pdf = self.base / "single.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        y = 60.0
        for index in range(14):
            page.insert_text((36 if index % 2 == 0 else 56, y),
                             "a single column paragraph line %d" % index, fontsize=9)
            y += 14
        doc.save(str(pdf))
        doc.close()
        lines = pdf_text.read_lines(pdf)
        self.assertEqual({ln.col for ln in lines}, {0})

    def test_seven_point_eight_pt_gap_splits_the_line(self):
        """Trends 栏缝只有 7.8pt：旧阈值 >8 不切，左右两栏粘成一句。"""
        spans = [{"bbox": (36.0, 10.0, 200.0, 19.0), "text": "left column tail"},
                 {"bbox": (207.8, 10.0, 300.0, 19.0), "text": "right column head"}]
        segments = pdf_text._split_at_edges(spans, [200.0])
        self.assertEqual(len(segments), 2)
        self.assertEqual("".join(s["text"] for s in segments[1]), "right column head")

    def test_three_pt_gap_inside_a_line_is_kept(self):
        spans = [{"bbox": (36.0, 10.0, 200.0, 19.0), "text": "a "},
                 {"bbox": (203.0, 10.0, 300.0, 19.0), "text": "b"}]
        self.assertEqual(len(pdf_text._split_at_edges(spans, [200.0])), 1)

    def test_helper_is_defined_once(self):
        """两份重复定义已经删掉：模块命名空间里只该剩一份。"""
        self.assertEqual(len([n for n in dir(pdf_text) if n == "_split_at_edges"]), 1)
        self.assertEqual(len([n for n in dir(pdf_text) if n == "_col_index"]), 1)


# --------------------------------------------------------------------------- #
# 2. GROBID <monogr> 回退 + arXiv 噪声
# --------------------------------------------------------------------------- #
def bibl_struct(xml: str):
    return ET.fromstring(xml)


MONOGR_BAHDANAU = """<biblStruct xmlns="http://www.tei-c.org/ns/1.0">
  <monogr>
    <title level="m">Neural machine translation by jointly learning to align and translate. CoRR, abs/1409.0473</title>
    <author><persName><surname>Bahdanau</surname><forename>Dzmitry</forename></persName></author>
    <author><persName><surname>Cho</surname><forename>Kyunghyun</forename></persName></author>
    <imprint><date when="2014"/></imprint>
  </monogr>
</biblStruct>"""

ANALYTIC_CHAPTER = """<biblStruct xmlns="http://www.tei-c.org/ns/1.0">
  <analytic><title level="a">A unified approach to interpreting model predictions</title></analytic>
  <monogr>
    <title level="m">Advances in Neural Information Processing Systems</title>
    <author><persName><surname>Lundberg</surname><forename>Scott</forename></persName></author>
  </monogr>
</biblStruct>"""


class GrobidMonogrFallbackTests(unittest.TestCase):
    def test_title_and_authors_come_from_monogr(self):
        ref = pdf_grobid._bibl_to_ref(bibl_struct(MONOGR_BAHDANAU))
        self.assertEqual(ref["authors"], ["Bahdanau D", "Cho K"])
        self.assertTrue(ref["title"].startswith("Neural machine translation"), ref["title"])
        self.assertNotIn("CoRR", ref["title"])
        self.assertNotIn("1409.0473", ref["title"])
        self.assertEqual(ref["journal"], "", "书名被当题名时 journal 不能再重复同一个串")
        self.assertEqual(ref["year"], 2014)

    def test_analytic_title_wins_and_book_becomes_journal(self):
        ref = pdf_grobid._bibl_to_ref(bibl_struct(ANALYTIC_CHAPTER))
        self.assertEqual(ref["title"], "A unified approach to interpreting model predictions")
        self.assertEqual(ref["journal"], "Advances in Neural Information Processing Systems")
        self.assertEqual(ref["authors"], ["Lundberg S"], "analytic 无作者时回退 monogr")

    def test_title_tail_cleaner_handles_both_noise_forms(self):
        self.assertEqual(pdf_grobid._clean_title_tail("Some title. arXiv:1705.07874v2"),
                         "Some title")
        self.assertEqual(pdf_grobid._clean_title_tail("Some title. CoRR, abs/1705.07874"),
                         "Some title")
        self.assertEqual(pdf_grobid._clean_title_tail("Some title 2017"), "Some title 2017")


# --------------------------------------------------------------------------- #
# 3. arXiv 编号 → 官方 DOI
# --------------------------------------------------------------------------- #
class ArxivDoiTests(unittest.TestCase):
    def test_recognises_four_citation_styles(self):
        cases = {
            "Bahdanau D. Neural machine translation. arXiv:1409.0473, 2014.":
                "10.48550/arXiv.1409.0473",
            "Lundberg S. A unified approach. CoRR, abs/1705.07874v2, 2017.":
                "10.48550/arXiv.1705.07874",
            "He K. Deep residual learning. https://arxiv.org/abs/1512.03385v3":
                "10.48550/arXiv.1512.03385",
            "Old style preprint. hep-th/9901001, 1999.":
                "10.48550/arXiv.hep-th/9901001",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(dofe.arxiv_doi(raw), [expected], "版本号必须被去掉")

    def test_plain_numbers_are_not_arxiv_ids(self):
        self.assertEqual(dofe.arxiv_doi("Table 2020.1234 shows the results"), [])

    def test_extract_dois_contract_is_untouched(self):
        """既有提取契约不变：普通 DOI 照旧，arXiv 编号不会凭空变成 DOI。"""
        self.assertEqual(dofe.extract_dois("See 10.1000/XYZ123 and arXiv:1409.0473"),
                         ["10.1000/xyz123"])
        self.assertEqual(dofe.extract_dois("no identifier here"), [])

    def test_append_is_deduped_and_capped_at_three(self):
        merged = dofe.with_arxiv_dois(
            ["10.1/a", "10.1/b"], "arXiv:1409.0473 and arXiv:1512.03385 and arXiv:1705.07874", 3)
        self.assertEqual(merged, ["10.1/a", "10.1/b", "10.48550/arXiv.1409.0473"])
        self.assertEqual(dofe.with_arxiv_dois(["10.48550/arxiv.1409.0473"],
                                              "arXiv:1409.0473", 3),
                         ["10.48550/arxiv.1409.0473"], "大小写不同也算重复")

    def test_pdf_build_ref_merges_arxiv_doi(self):
        raw = ("Bahdanau D, Cho K, Bengio Y. Neural machine translation by jointly learning "
               "to align and translate. arXiv:1409.0473, 2014.")
        built = doi_pdf_source._build_ref(dofe, pdf_grobid, pdf_title, 1,
                                          SimpleNamespace(text=raw), {})
        self.assertIn("10.48550/arXiv.1409.0473", built.ref.embedded_dois)
        self.assertEqual(built.tier, "B", "题名仍由 pick_title 决定，tier 口径不变")
        self.assertEqual(built.title_source, "dofe")
        self.assertEqual(built.ref.author, "Bahdanau D, Cho K, Bengio Y", "降级必须回填作者")
        self.assertEqual(built.ref.year, 2014)


# --------------------------------------------------------------------------- #
# 4. 无 GROBID 降级
# --------------------------------------------------------------------------- #
PDF_LINES = [
    "doi:10.1234/alpha",
    "Bahdanau D, Cho K. Neural machine translation by joint learning. J Test ML 2014; 3: 11-19.",
    "Lundberg S. A unified approach to interpreting model predictions. Proc Test 2017; 30: 1-9.",
]


class DegradedBackfillTests(unittest.TestCase):
    def _load(self, use_grobid=False):
        try:
            import pymupdf as _pymupdf
        except ModuleNotFoundError:  # pragma: no cover
            self.skipTest("缺少 pymupdf")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        pdf = make_pdf(Path(tmp.name) / "refs.pdf", ["References"] + PDF_LINES * 4)
        return doi_pdf_source.load_pdf(pdf, use_grobid=use_grobid,
                                       base="http://127.0.0.1:1")

    def test_make_reference_fills_author_year_journal(self):
        imp = self._load()
        self.assertEqual(imp.status, "ok")
        self.assertTrue(imp.degraded)
        filled = [e for e in imp.entries if e.ref.author]
        self.assertTrue(filled, "降级路径必须回填作者，否则整条无法检索")
        self.assertTrue(any(e.ref.year for e in imp.entries))
        self.assertTrue(any(e.ref.journal for e in imp.entries))

    def test_tier_and_title_source_are_unchanged(self):
        imp = self._load()
        self.assertTrue({e.tier for e in imp.entries} <= {"A", "B", "C"})
        self.assertTrue(all(e.title_source in ("dofe", "none") for e in imp.entries))
        self.assertEqual(sum(doi_pdf_source.tier_counts(imp).values()), len(imp.entries))


# --------------------------------------------------------------------------- #
# 5. PDF 条目放行规则
# --------------------------------------------------------------------------- #
def _reference(number="1", title="", dois=None):
    return dofe.Reference(number=number, raw="raw %s" % number, title=title,
                          author="", year=None, embedded_dois=list(dois or []))


class PdfGateTests(unittest.TestCase):
    def _run(self, cases, *, degraded):
        refs = [_reference(str(index + 1), title, dois)
                for index, (tier, title, dois) in enumerate(cases)]
        session = Session()
        session.replace(refs)
        import_result = SimpleNamespace(
            entries=[SimpleNamespace(ref=ref, tier=tier)
                     for ref, (tier, _t, _d) in zip(refs, cases)],
            degraded=degraded)
        orchestrator._gate_pdf_entries(session, import_result)
        return [entry.status for entry in session.entries]

    def test_embedded_dois_are_never_skipped(self):
        statuses = self._run([("C", "", ["10.1/x"])], degraded=False)
        self.assertEqual(statuses, ["UNSEARCHED"], "带 DOI 的 C 档也必须直查")

    def test_degraded_b_tier_with_title_is_allowed(self):
        statuses = self._run([("B", "A real looking reference title here", [])], degraded=True)
        self.assertEqual(statuses, ["UNSEARCHED"])

    def test_degraded_b_tier_without_title_stays_review(self):
        statuses = self._run([("B", "", [])], degraded=True)
        self.assertEqual(statuses, ["REVIEW"])

    def test_good_title_b_tier_allowed_without_degradation(self):
        title = "Winners and losers in a long-term study of grassland biodiversity"
        self.assertGreaterEqual(pdf_title.title_score(title), 0.70)
        statuses = self._run([("B", title, [])], degraded=False)
        self.assertEqual(statuses, ["UNSEARCHED"])

    def test_junk_title_b_tier_stays_review(self):
        self.assertLess(pdf_title.title_score("Cell 25, 591-602"), 0.70)
        statuses = self._run([("B", "Cell 25, 591-602", [])], degraded=False)
        self.assertEqual(statuses, ["REVIEW"])

    def test_a_tier_is_always_searchable(self):
        self.assertEqual(self._run([("A", "Some grobid title of a paper", [])], degraded=False),
                         ["UNSEARCHED"])


# --------------------------------------------------------------------------- #
# 6. Stage-1 并发确定性
# --------------------------------------------------------------------------- #
def _resolve_fake(ref, client, use_datacite, collect):
    """故意让后面的条目先返回，验证"按原序落库"。"""
    time.sleep(0.02 * (4 - int(ref.number)))
    collect(ref.number, [{"doi": "10.1/%s" % ref.number, "title": ref.title, "score": 0.9}])
    return dofe.Result(ref.number, "待核查", "10.1/%s" % ref.number, 0.9, "crossref",
                       ref.title, ref.title, "", ref.raw)


class ConcurrentSearchTests(unittest.TestCase):
    def _session(self):
        session = Session()
        session.replace([_reference("1", "first title of a paper"),
                         _reference("2", "second title of a paper"),
                         _reference("3", "third title of a paper")])
        return session

    def _run(self, workers):
        session = self._session()
        settings = SimpleNamespace(use_datacite=True, workers=workers, delay=0.0)
        with mock.patch.object(orchestrator.dofe, "resolve", side_effect=_resolve_fake):
            orchestrator._search_session(session, None, settings)
        return [(entry.ref.number, entry.status, entry.result.doi, entry.candidates)
                for entry in session.entries]

    def test_parallel_result_equals_serial_result(self):
        serial = self._run(1)
        parallel = self._run(3)
        self.assertEqual(parallel, serial, "并发必须与串行逐字段一致")
        self.assertEqual([row[0] for row in parallel], ["1", "2", "3"], "顺序必须是原序")
        self.assertTrue(all(row[1] == "REVIEW" for row in parallel))

    def test_parallel_is_actually_faster(self):
        started = time.monotonic()
        self._run(3)
        parallel = time.monotonic() - started
        started = time.monotonic()
        self._run(1)
        serial = time.monotonic() - started
        self.assertLess(parallel, serial, "workers=3 应该比 workers=1 快")

    def test_delay_forces_serial_path(self):
        session = self._session()
        settings = SimpleNamespace(use_datacite=True, workers=4, delay=0.2)
        order = []

        def slow(ref, client, use_datacite, collect):
            order.append(ref.number)
            return _resolve_fake(ref, client, use_datacite, collect)

        with mock.patch.object(orchestrator.dofe, "resolve", side_effect=slow):
            orchestrator._search_session(session, None, settings)
        self.assertEqual(order, ["1", "2", "3"], "delay > 0 必须走串行路径")


# --------------------------------------------------------------------------- #
# 7. Stage-2：漏条回退 / 镜像优先级 / 附件过滤
# --------------------------------------------------------------------------- #
DOI_A = "10.1234/alpha"
DOI_B = "10.1038/sj.bjc.6604199"
TITLE_A = "Chromatin assembly pathways in dividing cells"
TITLE_B = "Beta catenin signalling in colorectal tumour cells"
KEY = "OPENALEX-SECRET-KEY"


class _CountingSource:
    def __init__(self, name, base, *, enabled=True):
        self.name = name
        self.enabled = enabled
        self.base = base
        self.calls = []

    def fetch(self, *, doi, target="A", batch_id=None, item_id="0", **kwargs):
        self.calls.append(doi)
        slug = doi.replace("/", "-")
        return SourceResult(self.name, "CANDIDATES",
                            [Candidate(self.name, "%s/%s.pdf" % (self.base, slug),
                                       doi=doi, note="repo_pdf")])


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class BatchPrefetchFallbackTests(unittest.TestCase):
    """批次里没命中的 DOI 必须回退单条查源（`10.1038/sj.bjc.6604199` 实测漏条）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib-a"
        self.lib.mkdir(parents=True, exist_ok=True)
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))
        grobid_patch = mock.patch.object(pdf_grobid, "is_alive", return_value=False)
        grobid_patch.start()
        self.addCleanup(grobid_patch.stop)
        self.db = Database(self.paths.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.lib))

    def _record(self, doi, title):
        from litman.discovery import BibRecord
        return BibRecord(doi=doi, title=title, first_author_family="Smith",
                         year=2020, confirmation_status="confirmed", tier="A")

    def _pdf_lines(self, doi, title):
        return ["doi:%s" % doi, "Smith Wei", "2020", title]

    def test_missed_doi_still_gets_single_lookup(self):
        from litman.acquisition.builtin_sources.openalex_content import OpenAlexContentAdapter
        pdf_a = make_pdf(self.base / "a.pdf", self._pdf_lines(DOI_A, TITLE_A))
        pdf_b = make_pdf(self.base / "b.pdf", self._pdf_lines(DOI_B, TITLE_B))
        with LocalServer({}) as server:
            payload = {"results": [{"doi": "https://doi.org/" + DOI_A,
                                    "has_content": {"pdf": True},
                                    "content_urls": {"pdf": server.base + "/a.pdf"}}]}
            server.server.cfg["routes"].update({
                "/works": json_route(payload),
                "/a.pdf": (200, "application/pdf", pdf_a.read_bytes()),
                "/%s.pdf" % DOI_B.replace("/", "-"):
                    (200, "application/pdf", pdf_b.read_bytes()),
            })
            stub = _CountingSource("openalex", server.base)
            content = OpenAlexContentAdapter(HttpTransport(timeout=5), base_url=server.base,
                                             api_key=KEY)
            chain = SourceChain([content, stub],
                                PortableConfig(source_order=["openalex_content", "openalex"]),
                                sleep=lambda _s: None, min_interval_seconds=0)
            chain.allow_prefetch = True
            result = execute_bib_records(
                self.db, self.paths, PortableConfig(), "lib-a",
                [self._record(DOI_A, TITLE_A), self._record(DOI_B, TITLE_B)],
                source_chain=chain, allow_network=True)

        self.assertEqual(result.counts["archived_new"], 2, result.items)
        self.assertEqual(result.counts["failed"], 0)
        self.assertEqual(stub.calls, [DOI_B],
                         "只有批次里没命中的 DOI 才回退单条查源，命中的必须短路")
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 2)


class MirrorPriorityTests(unittest.TestCase):
    def test_openalex_content_is_strictly_first(self):
        content = Candidate("openalex_content", "https://content.openalex.org/works/W1.pdf",
                            note="openalex_content_pdf")
        self.assertEqual(candidate_priority(content), -1)

    def test_open_sources_keep_zero(self):
        for url, note in (
            ("https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC1&blobtype=pdf", "pmc_pdf"),
            ("https://pmc.ncbi.nlm.nih.gov/articles/PMC1/pdf/a.pdf", "pmc_pdf"),
            ("https://arxiv.org/pdf/2101.00001.pdf", "arxiv_pdf"),
        ):
            with self.subTest(url=url):
                self.assertEqual(candidate_priority(Candidate("x", url, note=note)), 0)

    def test_repository_one_publisher_two(self):
        self.assertEqual(candidate_priority(
            Candidate("x", "https://eprints.soton.ac.uk/1/1/p.pdf", note="oa_pdf")), 1)
        self.assertEqual(candidate_priority(
            Candidate("x", "https://onlinelibrary.wiley.com/doi/pdf/10.1/a", note="oa_pdf")), 2)

    def test_ranking_puts_content_before_everything(self):
        rows = rank_candidates([
            Candidate("x", "https://onlinelibrary.wiley.com/doi/pdf/10.1/a", note="oa_pdf"),
            Candidate("x", "https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC1", note="pmc_pdf"),
            Candidate("x", "https://eprints.soton.ac.uk/1/1/p.pdf", note="oa_pdf"),
            Candidate("openalex_content", "https://content.openalex.org/works/W1.pdf",
                      note="openalex_content_pdf"),
        ])
        self.assertTrue(rows[0].url.startswith("https://content.openalex.org/"), rows)
        self.assertTrue(rows[-1].url.startswith("https://onlinelibrary.wiley.com"), rows)

    def test_figshare_supplementary_is_dropped(self):
        rows = normalize_candidate_urls([
            Candidate("x", "https://figshare.com/articles/Supplementary_Data/1", note="oa_pdf"),
            Candidate("x", "https://figshare.com/articles/supplemental_material/2", note="oa_pdf"),
            Candidate("x", "https://figshare.com/ndownloader/files/3", note="oa_pdf"),
        ])
        self.assertEqual([c.url for c in rows], ["https://figshare.com/ndownloader/files/3"])

    def test_non_figshare_supplementary_link_is_untouched(self):
        url = "https://example.org/supplementary_data/table1.pdf"
        self.assertEqual([c.url for c in normalize_candidate_urls([Candidate("x", url)])], [url])


class OpenAlexApiKeyTests(unittest.TestCase):
    def _client(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return dofe.ApiClient("", 0.0, 5.0, Path(tmp.name) / "cache.json")

    def test_key_goes_into_authorization_header_only(self):
        client = self._client()
        with mock.patch.dict(os.environ, {"OPENALEX_API_KEY": "OA-SECRET"}):
            with mock.patch.object(client, "get", return_value={"results": []}) as fake:
                client.openalex_search(_reference("1", "a title to search for"))
        _args, kwargs = fake.call_args
        self.assertEqual(kwargs["headers_extra"], {"Authorization": "Bearer OA-SECRET"})
        self.assertNotIn("OA-SECRET", str(kwargs.get("params", "")))

    def test_without_key_no_authorization_header(self):
        client = self._client()
        env = {k: v for k, v in os.environ.items() if k != "OPENALEX_API_KEY"}
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch.object(client, "get", return_value={"results": []}) as fake:
                client.openalex_search(_reference("1", "a title to search for"))
        self.assertIsNone(fake.call_args[1]["headers_extra"])

    def test_first_network_retry_waits_half_a_second(self):
        client = self._client()
        client.opener = mock.Mock()
        client.opener.open.side_effect = OSError("ssl handshake failed")
        started = time.monotonic()
        with self.assertRaises(RuntimeError):
            client.get("https://api.openalex.org/works", {"x": "1"}, attempts=2, timeout=1)
        elapsed = time.monotonic() - started
        self.assertGreaterEqual(elapsed, 0.35, "必须真的等过一次重试")
        self.assertLess(elapsed, 1.4, "首次重试等待必须从 1.5s 降到 0.5s")


if __name__ == "__main__":
    unittest.main()
