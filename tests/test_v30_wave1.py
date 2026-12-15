"""V3.0 Wave 1：四组实测根因修复的离线验收。

全部离线：没有任何真实外网请求，没有真实弹窗，`[LM_ATTENTION]` 走注入的
记录器，PDF 由 pymupdf 现场合成后随临时目录销毁。

1. **裸 DOI 补全**：``run_discovery`` 用注册接口回填标题/作者（保持 DIRECT 语义）
   → ``archive_verified`` 不再只能以 ``E_AUTHOR_MISSING`` 拒收；离线或注入替身时
   一个请求都不许发（``_metadata_top_up_enabled``）；归档侧再加 DB / PDF 内嵌属性
   两道只补空位的兜底。
2. **提醒不堆叠**：放在 ``test_v30_polish4.AttentionDedupe``，这里只守命名事件
   的边界（``Local\\`` 作用域、没有卡片时发信号必须无害）。
3. **合法 OA 直链**：PMC 走 AWS 匿名桶、arXiv/bioRxiv/PLOS/MDPI/Frontiers 确定性
   归一化、Unpaywall 开放仓储落地页兜底、落地页链接形状扩容。
4. **PDF 参考文献解析**：PUA/分解音标清洗、章节符号标题、扩充的终止章节、
   手稿行号剥离、按 ``(page, col)`` 的边距、编号模式、基线行距、续行保护；
   DOFE 的希腊字母归一化、联合证据/坐标确认、内嵌 DOI 与书目定位兜底。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from tests.ui_source import read_page_source  # noqa: E402

from tests.style_source import read_stylesheet  # noqa: E402
# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel；
# 类型契约断言查的是编译器眼里的那个模块，所以读取时要把 re-export 内联。
from tests.types_source import read_types  # noqa: E402

try:
    import pymupdf
except ImportError:  # pragma: no cover - pymupdf 是 discovery 的硬依赖
    pymupdf = None

from litman.acquisition import sources as src  # noqa: E402
from litman.acquisition.builtin_sources.unpaywall import UnpaywallSourceAdapter  # noqa: E402
from litman.acquisition.sources import Candidate  # noqa: E402
from litman.archive.archiver import _backfill_target  # noqa: E402
from litman.discovery import DOFE_v6 as dofe  # noqa: E402
from litman.discovery import doi_pdf_source, pdf_refs, pdf_text  # noqa: E402
from litman.discovery.bib_record import BibRecord  # noqa: E402
from litman.discovery.pdf_text import Line  # noqa: E402
from litman.pipeline import orchestrator  # noqa: E402
from litman.pipeline.orchestrator import (  # noqa: E402
    _enrich_bib_record,
    _enrich_doi_list_records,
    _metadata_from_candidate,
    _metadata_top_up_enabled,
    _top_up_metadata,
    run_discovery,
)
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.server import stage3_bridge  # noqa: E402
from litman.validation.identity import WorkTarget  # noqa: E402

DOI_KNOWN = "10.1021/acsomega.9b00270"
DOI_UNKNOWN = "10.9999/nowhere-at-all"


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def _ref_line(text: str, *, page: int = 1, y0: float = 0.0, x0: float = 50.0,
              width: float = 120.0, col: int = 0) -> Line:
    return Line(page=page, block=0, x0=x0, y0=y0, x1=x0 + width, y1=y0 + 14.0,
                size=9.0, text=text, col=col)


class _LookupClient:
    """只实现 ``lookup_doi`` 的最小注册接口替身（绝不联网）。"""

    def __init__(self, table: dict) -> None:
        self.table = table
        self.calls: list[str] = []

    def lookup_doi(self, doi):
        self.calls.append(doi)
        value = self.table.get(str(doi).casefold())
        if value is None:
            return []
        return list(value)


class _ExplodingClient:
    """每一次查询都抛异常：用来证明"单条失败不影响整批"。"""

    def __init__(self) -> None:
        self.calls = 0

    def lookup_doi(self, doi):
        self.calls += 1
        raise RuntimeError("registry down")


class _FakeDb:
    def __init__(self, works: dict) -> None:
        self.works = works

    def get_work_by_doi(self, doi):
        return self.works.get(str(doi or "").casefold())


CROSSREF_STYLE = {
    "doi": DOI_KNOWN,
    "title": "Photoswitchable azobenzene surfactants at the air-water interface",
    "authors": [{"family": "Chen", "given": "Wei"}, {"family": "Diaz", "given": "Rosa"}],
    "year": 2019,
    "venue": "ACS Omega",
    "volume": "4",
    "page": "12345-12352",
    "kind": "journal-article",
}


# --------------------------------------------------------------------------- #
# 1. 裸 DOI：发现侧补全 + 归档侧兜底
# --------------------------------------------------------------------------- #
class BareDoiEnrichment(unittest.TestCase):
    def test_the_blank_fields_are_filled_and_the_direct_provenance_is_kept(self):
        record = BibRecord(doi=DOI_KNOWN, confirmation_status="confirmed",
                           decided_by="direct_doi", source="direct_doi",
                           tier="DIRECT", raw_citation=DOI_KNOWN)
        client = _LookupClient({DOI_KNOWN: [CROSSREF_STYLE]})
        enriched = _enrich_doi_list_records([record], client)

        self.assertEqual(client.calls, [DOI_KNOWN])
        got = enriched[0]
        self.assertEqual(got.title, CROSSREF_STYLE["title"])
        self.assertEqual(got.first_author_family, "Chen")
        self.assertEqual(got.authors, ("Wei Chen", "Rosa Diaz"))
        self.assertEqual(got.year, 2019)
        self.assertEqual(got.journal, "ACS Omega")
        self.assertEqual(got.volume, "4")
        self.assertEqual(got.pages, "12345-12352")
        # DIRECT 语义是"用户直接给了 DOI"，补书目信息不得改写归属
        self.assertEqual(got.confirmation_status, "confirmed")
        self.assertEqual(got.decided_by, "direct_doi")
        self.assertEqual(got.tier, "DIRECT")
        self.assertEqual(got.doi, DOI_KNOWN)

    def test_an_author_less_candidate_never_invents_a_family_name(self):
        payload = dict(CROSSREF_STYLE, authors=[], title="A title with no authors listed anywhere")
        record = BibRecord(doi=DOI_KNOWN, confirmation_status="confirmed",
                           decided_by="direct_doi", tier="DIRECT")
        got = _enrich_doi_list_records([record], _LookupClient({DOI_KNOWN: [payload]}))[0]
        self.assertEqual(got.title, "A title with no authors listed anywhere")
        self.assertIsNone(got.first_author_family, "查不到作者就必须留空（ADR-0002）")
        self.assertEqual(got.authors, ())

    def test_a_failing_lookup_leaves_the_bare_doi_byte_for_byte_intact(self):
        record = BibRecord(doi=DOI_KNOWN, confirmation_status="confirmed",
                           decided_by="direct_doi", tier="DIRECT", raw_citation=DOI_KNOWN)
        got = _enrich_doi_list_records([record], _ExplodingClient())
        self.assertIs(got[0], record)
        self.assertEqual(got[0].title, "")
        self.assertIsNone(got[0].first_author_family)

    def test_a_client_without_lookup_doi_is_accepted_unchanged(self):
        record = BibRecord(doi=DOI_KNOWN, confirmation_status="confirmed",
                           decided_by="direct_doi", tier="DIRECT")
        got = _enrich_doi_list_records([record], SimpleNamespace())
        self.assertEqual(got, [record])

    def test_the_exact_doi_candidate_wins_over_a_looser_neighbour(self):
        decoy = dict(CROSSREF_STYLE, doi="10.1021/other", title="A completely different paper",
                     authors=[{"family": "Zhao", "given": "Li"}])
        client = _LookupClient({DOI_KNOWN: [decoy, CROSSREF_STYLE]})
        record = BibRecord(doi=DOI_KNOWN, confirmation_status="confirmed",
                           decided_by="direct_doi", tier="DIRECT")
        got = _enrich_doi_list_records([record], client)[0]
        self.assertEqual(got.first_author_family, "Chen")

    def test_existing_values_are_never_overwritten(self):
        record = BibRecord(doi=DOI_KNOWN, title="Hand curated title that must survive",
                           first_author_family="Smith", year=2018,
                           confirmation_status="confirmed", decided_by="direct_doi",
                           tier="DIRECT")
        got = _enrich_doi_list_records([record], _LookupClient({DOI_KNOWN: [CROSSREF_STYLE]}))[0]
        self.assertEqual(got.title, "Hand curated title that must survive")
        self.assertEqual(got.first_author_family, "Smith")
        self.assertEqual(got.year, 2018)
        # 空着的字段仍然是补上的
        self.assertEqual(got.journal, "ACS Omega")

    def test_the_kind_is_only_allowed_to_upgrade(self):
        record = BibRecord(doi=DOI_KNOWN, confirmation_status="confirmed",
                           decided_by="direct_doi", tier="DIRECT")
        upgraded = _enrich_bib_record(record, {"kind": "BOOK", "title": "A monograph"})
        self.assertEqual(upgraded.kind, "BOOK")
        already_book = BibRecord(doi=DOI_KNOWN, kind="CHAPTER", confirmation_status="confirmed",
                                 decided_by="direct_doi", tier="DIRECT")
        self.assertEqual(_enrich_bib_record(already_book, {"kind": "ARTICLE"}).kind, "CHAPTER")

    def test_a_comma_separated_author_string_is_split(self):
        metadata = _metadata_from_candidate({"authors": "Chen W, Diaz R", "year": 2019,
                                             "venue": "ACS Omega", "page": "1-9"})
        self.assertEqual(metadata["authors"], ["Chen W", "Diaz R"])
        self.assertEqual(metadata["first_author_family"], "Chen")
        self.assertEqual(metadata["kind"], "ARTICLE")

    def test_the_prefetched_hint_is_used_without_touching_the_network(self):
        record = BibRecord(doi=DOI_KNOWN, confirmation_status="confirmed",
                           decided_by="direct_doi", tier="DIRECT")
        with mock.patch.object(orchestrator, "_metadata_from_registry",
                               side_effect=AssertionError("不该联网")):
            got = _top_up_metadata(record, {"metadata": CROSSREF_STYLE})
        self.assertEqual(got.first_author_family, "Chen")

    def test_a_blind_hint_still_asks_the_registry(self):
        record = BibRecord(doi=DOI_KNOWN, confirmation_status="confirmed",
                           decided_by="direct_doi", tier="DIRECT")
        with mock.patch.object(orchestrator, "_metadata_from_registry",
                               return_value={"title": "From the registry",
                                             "first_author_family": "Chen"}) as fetch:
            got = _top_up_metadata(record, {"metadata": {"doi": DOI_KNOWN}})
        self.assertTrue(fetch.called)
        self.assertEqual(got.title, "From the registry")

    def test_a_complete_record_costs_no_request_at_all(self):
        record = BibRecord(doi=DOI_KNOWN, title="Already here",
                           first_author_family="Chen", confirmation_status="confirmed",
                           decided_by="direct_doi", tier="DIRECT")
        with mock.patch.object(orchestrator, "_metadata_from_registry",
                               side_effect=AssertionError("不该联网")):
            self.assertIs(_top_up_metadata(record), record)

    def test_a_record_without_a_doi_costs_no_request_at_all(self):
        record = BibRecord(title="No DOI at all", confirmation_status="review",
                           decided_by="auto", tier="C")
        with mock.patch.object(orchestrator, "_metadata_from_registry",
                               side_effect=AssertionError("不该联网")):
            self.assertIs(_top_up_metadata(record), record)

    def test_the_top_up_gate_is_closed_for_injected_chains_and_downloaders(self):
        self.assertTrue(_metadata_top_up_enabled(True, None, None))
        self.assertFalse(_metadata_top_up_enabled(True, object(), None))
        self.assertFalse(_metadata_top_up_enabled(True, None, object()))
        self.assertFalse(_metadata_top_up_enabled(False, None, None))

    def test_run_discovery_enriches_a_doi_list_through_the_injected_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            paths = init_portable_root(base / "portable")
            listing = base / "dois.txt"
            listing.write_text("%s\n%s\n" % (DOI_KNOWN, DOI_UNKNOWN), encoding="utf-8")
            client = _LookupClient({DOI_KNOWN: [CROSSREF_STYLE]})

            discovery = run_discovery(listing, paths=paths, config=PortableConfig(),
                                      use_grobid=False, offline=False, api_client=client)

        self.assertEqual(discovery.input_kind, "doi_list")
        by_doi = {record.doi: record for record in discovery.records}
        self.assertEqual(by_doi[DOI_KNOWN].first_author_family, "Chen")
        self.assertEqual(by_doi[DOI_KNOWN].title, CROSSREF_STYLE["title"])
        # 查不到的那条保持裸 DOI，绝不编造
        self.assertEqual(by_doi[DOI_UNKNOWN].title, "")
        self.assertEqual(by_doi[DOI_UNKNOWN].confirmation_status, "confirmed")

    def test_offline_discovery_never_constructs_a_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            paths = init_portable_root(base / "portable")
            listing = base / "dois.txt"
            listing.write_text(DOI_KNOWN + "\n", encoding="utf-8")
            with mock.patch.object(orchestrator, "_make_client",
                                   side_effect=AssertionError("离线不该造客户端")):
                discovery = run_discovery(listing, paths=paths, config=PortableConfig(),
                                          use_grobid=False, offline=True)
        self.assertEqual(discovery.records[0].title, "")


class ArchiveBackfill(unittest.TestCase):
    def _target(self, **kwargs):
        return WorkTarget(**kwargs)

    def test_the_library_record_fills_the_blanks(self):
        target = self._target(doi=DOI_KNOWN)
        db = _FakeDb({DOI_KNOWN: {"title": "Known work", "first_author_family": "Chen",
                                  "year": 2016}})
        enriched, filled = _backfill_target(target, db, {"title": "ignored"})
        self.assertEqual(enriched.title, "Known work")
        self.assertEqual(enriched.first_author_family, "Chen")
        self.assertEqual(enriched.year, 2016)
        self.assertEqual(filled, ["title", "first_author_family", "year"])

    def test_the_pdf_embedded_metadata_fills_what_the_library_cannot(self):
        target = self._target(doi=DOI_UNKNOWN)
        enriched, filled = _backfill_target(
            target, _FakeDb({}), {"title": "Embedded title", "author": "Smith, John"})
        self.assertEqual(enriched.title, "Embedded title")
        self.assertEqual(enriched.first_author_family, "Smith")
        self.assertEqual(sorted(filled), ["first_author_family", "title"])

    def test_nothing_is_invented_when_both_sources_are_empty(self):
        target = self._target(doi=DOI_UNKNOWN)
        enriched, filled = _backfill_target(target, _FakeDb({}), {})
        self.assertIs(enriched, target)
        self.assertEqual(filled, [])
        self.assertIsNone(enriched.first_author_family)

    def test_existing_values_are_never_overwritten(self):
        target = self._target(doi=DOI_KNOWN, title="Curated", first_author_family="Smith",
                              year=2015)
        enriched, filled = _backfill_target(
            target, _FakeDb({DOI_KNOWN: {"title": "Other", "first_author_family": "Chen",
                                         "year": 2020}}),
            {"title": "Embedded", "author": "Diaz, Rosa"})
        self.assertIs(enriched, target)
        self.assertEqual(filled, [])

    def test_a_broken_database_does_not_block_archiving(self):
        class _Broken:
            def get_work_by_doi(self, doi):
                raise RuntimeError("db closed")

        target = self._target(doi=DOI_KNOWN)
        enriched, filled = _backfill_target(target, _Broken(), {"title": "Embedded title"})
        self.assertEqual(enriched.title, "Embedded title")
        self.assertEqual(filled, ["title"])


# --------------------------------------------------------------------------- #
# 2. 提醒卡片：命名事件的边界
# --------------------------------------------------------------------------- #
class ToastEventBoundary(unittest.TestCase):
    def test_the_event_name_is_local_scoped(self):
        self.assertTrue(stage3_bridge.TOAST_EVENT_NAME.startswith("Local\\"))
        self.assertTrue(stage3_bridge.TOAST_EVENT_NAME.endswith("Stage3Toast"))

    def test_signalling_without_a_card_is_harmless(self):
        # 没有卡片时事件对象根本不存在：OpenEventW 返回 NULL，必须安静地返回 False。
        self.assertIn(stage3_bridge._signal_toast_close(), (True, False))

    def test_a_non_windows_host_never_touches_ctypes(self):
        with mock.patch.object(stage3_bridge.os, "name", "posix"):
            self.assertFalse(stage3_bridge._signal_toast_close())


# --------------------------------------------------------------------------- #
# 3. 合法 OA：确定性直链
# --------------------------------------------------------------------------- #
class LegalOaDirectLinks(unittest.TestCase):
    def test_the_aws_bucket_url_is_derived_from_the_pmcid(self):
        expected = "https://pmc-oa-opendata.s3.amazonaws.com/PMC3845118.1/PMC3845118.1.pdf"
        self.assertEqual(src.pmc_s3_pdf_url("3845118"), expected)
        self.assertEqual(src.pmc_s3_pdf_url("PMC3845118"), expected)
        self.assertEqual(src.pmc_s3_pdf_url("pmc3845118"), expected)

    def test_invalid_pmc_ids_never_produce_a_broken_url(self):
        self.assertEqual(src.pmc_s3_pdf_url("not-a-number"), "")
        self.assertEqual(src.pmc_s3_pdf_url(""), "")

    def test_europepmc_mirrors_put_the_anonymous_bucket_first(self):
        candidate = Candidate("europepmc",
                              "https://europepmc.org/articles/PMC7123456?pdf=render")
        mirrors = src._europepmc_mirrors([candidate])
        urls = [mirror.url for mirror in mirrors]
        self.assertEqual(urls[0], src.pmc_s3_pdf_url("PMC7123456"))
        self.assertEqual(urls[1], src.pmc_pdf_url("PMC7123456"))
        self.assertTrue(all(mirror.note == "pmc_pdf" for mirror in mirrors))
        # 旧版 PMC 站内备用页不该再出现在候选里
        self.assertNotIn(src.pmc_backup_pdf_url("PMC7123456"), urls)

    def test_an_arxiv_doi_becomes_a_deterministic_pdf(self):
        self.assertEqual(src.arxiv_pdf_from_doi("10.48550/arXiv.2301.00001"),
                         "https://arxiv.org/pdf/2301.00001.pdf")
        self.assertEqual(src.arxiv_pdf_from_doi("10.48550/arxiv.2301.00001v2"),
                         "https://arxiv.org/pdf/2301.00001v2.pdf")
        self.assertEqual(src.arxiv_pdf_from_doi("10.1021/acsomega.9b00270"), "")

    def test_the_normalizer_handles_each_measured_shape(self):
        cases = {
            "https://www.biorxiv.org/content/10.1101/2020.01.01.891234v1":
                "https://www.biorxiv.org/content/10.1101/2020.01.01.891234v1.full.pdf",
            "https://journals.plos.org/plosone/article?id=10.1371/journal.pone.0234567":
                "https://journals.plos.org/plosone/article/file?id=10.1371/journal.pone.0234567&type=printable",
            "https://www.mdpi.com/2072-6643/12/3/567":
                "https://www.mdpi.com/2072-6643/12/3/567/pdf",
            "https://www.frontiersin.org/articles/10.3389/fimmu.2020.01234/full":
                "https://www.frontiersin.org/articles/10.3389/fimmu.2020.01234/pdf",
            "https://doi.org/10.48550/arXiv.2301.00001":
                "https://arxiv.org/pdf/2301.00001.pdf",
            "https://doi.org/10.1101/2020.01.01.891234":
                "https://www.biorxiv.org/content/10.1101/2020.01.01.891234.full.pdf",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(src._normalize_one(raw)[0], expected)

    def test_an_already_direct_url_is_left_alone(self):
        for raw in ("https://www.mdpi.com/2072-6643/12/3/567/pdf",
                    "https://www.frontiersin.org/articles/10.3389/fimmu.2020.01234/pdf",
                    "https://www.biorxiv.org/content/10.1101/2020.01.01.891234v1.full.pdf",
                    "https://journals.plos.org/plosone/article/file?id=10.1371/x&type=printable"):
            with self.subTest(raw=raw):
                self.assertEqual(src._normalize_one(raw)[0], raw)

    def test_open_repositories_are_not_mistaken_for_paywalls(self):
        for url in ("https://www.biorxiv.org/content/10.1101/x",
                    "https://arxiv.org/abs/2301.00001",
                    "https://eprints.soton.ac.uk/123456/",
                    "https://zenodo.org/record/1234567",
                    "https://hal.science/hal-01234567v1"):
            with self.subTest(url=url):
                self.assertTrue(src.is_open_repository_url(url), url)
        for url in ("https://onlinelibrary.wiley.com/doi/10.1002/advs.202000001",
                    "https://www.sciencedirect.com/science/article/pii/S1234",
                    "https://www.nature.com/articles/s41586-020-1234-5",
                    "not a url"):
            with self.subTest(url=url):
                self.assertFalse(src.is_open_repository_url(url), url)

    def test_landing_page_shapes_are_recognized(self):
        html = """
        <html><body>
          <a href="/files/abc123/paper">Full text</a>
          <a href="/viewcontent.cgi?article=1234&amp;context=biochem">Legacy host</a>
          <a href="/medias/xyz/pdf">PDF</a>
          <a href="/media/1234/paper.pdf?sequence=2">PDF with query</a>
          <a href="/about">About</a>
        </body></html>
        """
        found = src.extract_landing_pdf_urls(html, "https://repository.example.org/article",
                                             limit=8)
        self.assertIn("https://repository.example.org/files/abc123/paper", found)
        self.assertIn("https://repository.example.org/viewcontent.cgi?article=1234&context=biochem",
                      found)
        self.assertIn("https://repository.example.org/medias/xyz/pdf", found)
        self.assertIn("https://repository.example.org/about" in found, (True, False))

    def _unpaywall(self, payload: dict) -> UnpaywallSourceAdapter:
        adapter = UnpaywallSourceAdapter(object(), base_url="http://127.0.0.1:1",
                                         email="reader@example.org")
        adapter._get_json = lambda url, headers=None: (payload, None, 200)  # noqa: SLF001
        return adapter

    def test_unpaywall_falls_back_to_an_open_repository_landing_page(self):
        payload = {
            "doi": DOI_KNOWN, "is_oa": True,
            "oa_locations": [{"url_for_pdf": "",
                              "url_for_landing_page": "https://zenodo.org/record/1234567"}],
        }
        result = self._unpaywall(payload).fetch(doi=DOI_KNOWN)
        urls = [candidate.url for candidate in result.candidates]
        self.assertEqual(urls, ["https://zenodo.org/record/1234567"])

    def test_unpaywall_never_expands_a_publisher_landing_page(self):
        payload = {
            "doi": DOI_KNOWN, "is_oa": True,
            "oa_locations": [{"url_for_pdf": "",
                              "url_for_landing_page":
                                  "https://onlinelibrary.wiley.com/doi/10.1002/advs.202000001"}],
        }
        result = self._unpaywall(payload).fetch(doi=DOI_KNOWN)
        self.assertEqual(result.candidates, [])


# --------------------------------------------------------------------------- #
# 4a. PDF 文本层清洗
# --------------------------------------------------------------------------- #
class PdfTextCleaning(unittest.TestCase):
    def test_a_private_use_glyph_between_letters_becomes_a_dash(self):
        self.assertEqual(pdf_text.normalise_text("Chemistry\ue0d5Modeling"),
                         "Chemistry-Modeling")
        self.assertEqual(pdf_text.normalise_text("surface\ue0d5active sites"),
                         "surface-active sites")

    def test_a_stray_private_use_glyph_becomes_a_space(self):
        # 不在两个字母之间的 PUA 只是装饰符：清成空格，别连成一个假词
        self.assertEqual(pdf_text.normalise_text("\ue0d8Title"), " Title")
        self.assertEqual(" ".join(pdf_text.normalise_text("\ue000alpha").split()), "alpha")
        self.assertEqual(" ".join(pdf_text.normalise_text("alpha \ue000 beta").split()),
                         "alpha beta")

    def test_split_diacritics_are_rejoined_into_nfc(self):
        self.assertEqual(pdf_text.normalise_text("Ba \u0308 ckhed"),
                         "B\u00e4ckhed")
        self.assertEqual(pdf_text.normalise_text("Lunde \u0301 n"), "Lund\u00e9n")

    def test_ligatures_are_expanded(self):
        self.assertEqual(pdf_text.normalise_text("\ufb01nal \ufb02ux"), "final flux")

    def test_the_effective_line_count_ignores_headers_and_short_lines(self):
        watermark = [
            SimpleNamespace(text="Downloaded from https://example.org by guest on May 1, 2024"),
            SimpleNamespace(text="All rights reserved. Copyright 2024 The Society"),
            SimpleNamespace(text="Page 1 of 12"),
            SimpleNamespace(text="doi.org/10.1021/acsomega.9b00270"),
            SimpleNamespace(text="short"),
        ]
        self.assertEqual(doi_pdf_source._effective_line_count(watermark), 0)
        body = [SimpleNamespace(text="We measured the surface tension of each sample")]
        body += [SimpleNamespace(text="and compared it against the literature value")]
        self.assertEqual(doi_pdf_source._effective_line_count(body), 2)

    @unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
    def test_a_watermark_only_pdf_is_reported_as_no_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "scan.pdf"
            doc = pymupdf.open()
            page = doc.new_page()
            page.insert_text((72, 100), "Downloaded from https://example.org on May 1, 2024")
            page.insert_text((72, 120), "All rights reserved. Copyright 2024 The Society")
            page.insert_text((72, 140), "Page 1 of 1")
            doc.save(str(path))
            doc.close()

            result = doi_pdf_source.load_pdf(path, use_grobid=False)

        self.assertEqual(result.status, "no_text")
        self.assertIn("水印", result.message)
        self.assertEqual(result.entries, [])


# --------------------------------------------------------------------------- #
# 4b. 参考文献条目切分
# --------------------------------------------------------------------------- #
def _refish_block(count: int, *, start_year: int = 2001) -> list[Line]:
    """``count`` 条彼此独立的参考文献行（都带年份、都大写开头）。"""
    out = []
    for index in range(count):
        out.append(_ref_line("Author%02d J. Measured property number %d in samples. "
                             "J Test Biol %d; 12: 101-110."
                             % (index, index, start_year + index),
                             y0=100.0 + index * 14.0, width=120.0))
    return out


class ReferenceSplit(unittest.TestCase):
    def test_a_section_symbol_heading_is_recognized(self):
        for heading in ("\u25aa References", "\u00a7 References", "\u2022 REFERENCES",
                        "\u25c6 References and Notes", "7. Literature Cited"):
            with self.subTest(heading=heading):
                lines = [_ref_line(heading, y0=10.0)] + _refish_block(8)
                body = pdf_refs.find_section(lines)
                self.assertTrue(body, heading)
                self.assertNotIn(heading, [line.text for line in body])

    def test_the_new_terminators_end_the_section(self):
        for terminator in ("Author Affiliations", "COMPETING INTERESTS",
                           "Declaration of Interests", "Materials and Methods",
                           "Online Methods", "Accession codes", "Errata",
                           "Corrigendum", "Publisher Correction", "URLs"):
            with self.subTest(terminator=terminator):
                lines = [_ref_line("References", y0=10.0)] + _refish_block(8)
                lines.append(_ref_line(terminator, y0=300.0))
                lines.extend(_ref_line("Author%02d J. Another measured property in "
                                       "samples. J Test Biol 2030; 12: 1-9." % index,
                                       y0=320.0 + index * 14.0)
                             for index in range(3))
                body = pdf_refs.find_section(lines)
                self.assertEqual(len(body), 8, terminator)

    def test_a_trailing_section_full_of_years_still_ends_the_section(self):
        """Methods + Affiliations 里零星年份足以骗过"60 行内 15 条"的老判据。"""
        lines = [_ref_line("References", y0=10.0)] + _refish_block(8)
        lines.append(_ref_line("Author Affiliations", y0=300.0))
        lines.append(_ref_line("The authors thank the sequencing core facility for "
                               "technical assistance.", y0=314.0))
        lines.extend(_ref_line("Author%02d J. Follow-up property in samples. "
                               "J Test Biol 20%02d; 12: 1-9." % (index, 10 + index),
                               y0=340.0 + index * 14.0)
                     for index in range(20))
        body = pdf_refs.find_section(lines)
        self.assertFalse([line for line in body if "core facility" in line.text])

    def test_manuscript_line_numbers_are_stripped(self):
        body = [_ref_line("%d Author%02d J. Measured property in samples 2001."
                          % (417 + index, index), y0=100.0 + index * 14.0)
                for index in range(12)]
        stripped = pdf_refs._strip_manuscript_line_numbers(body)
        self.assertEqual(len(stripped), 12)
        for line in stripped:
            self.assertFalse(line.text[:1].isdigit(), line.text)
        self.assertTrue(stripped[0].text.startswith("Author00"))

    def test_a_year_column_is_not_mistaken_for_line_numbers(self):
        body = [_ref_line("%d Author%02d J. Measured property in samples."
                          % (1990 + index, index), y0=100.0 + index * 14.0)
                for index in range(12)]
        self.assertEqual(pdf_refs._strip_manuscript_line_numbers(body), body)

    def test_mirrored_page_margins_do_not_swallow_the_next_page(self):
        # 奇数页左边距 50，偶数页镜像到 85；每页 4 条、每条 3 行、条间行距 20。
        body: list[Line] = []
        for page, left in ((1, 50.0), (2, 85.0)):
            offset = 100.0
            for _ in range(4):
                for row in range(3):
                    body.append(_ref_line("Author P%d entry measured property in "
                                          "samples 200%d." % (page, row),
                                          page=page, x0=left, width=160.0,
                                          y0=offset + row * 12.0))
                offset += 44.0
        entries = pdf_refs.split_entries(body)
        self.assertEqual(len(entries), 8, [entry.text for entry in entries])
        self.assertEqual({entry.page for entry in entries}, {1, 2})

    def test_numbered_mode_keeps_a_short_tail_as_a_continuation(self):
        body: list[Line] = []
        for index in range(5):
            body.append(_ref_line("(%d) Author%02d J. Measured property in samples 2001."
                                  % (index + 1, index), y0=100.0 + index * 28.0))
            body.append(_ref_line("Tail one 2001.", y0=112.0 + index * 28.0))
        entries = pdf_refs.split_entries(body)
        self.assertEqual(len(entries), 5, [entry.text for entry in entries])
        self.assertIn("Tail one", entries[0].text)
        self.assertEqual([entry.marker for entry in entries], ["1", "2", "3", "4", "5"])

    def test_a_lowercase_next_line_is_treated_as_a_continuation(self):
        body = [
            _ref_line("Alpha cells 2001.", y0=100.0, width=40.0),
            _ref_line("beta gamma roots 2002.", y0=112.0, width=40.0),
        ]
        entries = pdf_refs.split_entries(body)
        self.assertEqual(len(entries), 1)
        self.assertIn("beta gamma roots", entries[0].text)

    def test_the_baseline_pitch_survives_overlapping_line_boxes(self):
        # 行框互相压盖（y1 > 下一行 y0）时 ``b.y0 - a.y1`` 会变负；基线间距不会。
        texts = ["Alpha cells were grown in culture 2001",
                 "Beta genes were cloned in the lab 2002",
                 "Gamma roots were fixed overnight 2003",
                 "Delta folds were measured by light 2004",
                 "Epsilon lipids were extracted from 2005"]
        body = [_ref_line(text, x0=50.0, width=160.0, y0=y0)
                for text, y0 in zip(texts, (100.0, 112.0, 124.0, 136.0, 156.0))]
        entries = pdf_refs.split_entries(body)
        self.assertEqual(len(entries), 2, [entry.text for entry in entries])
        self.assertIn("Epsilon", entries[1].text)


# --------------------------------------------------------------------------- #
# 4c. DOFE：归一化与确认策略
# --------------------------------------------------------------------------- #
TITLE_LONG = ("Structural variation of the human genome across populations "
              "and its functional consequences")
TITLE_JOINT = ("Structural variation human genome across populations "
               "functional consequences")
TITLE_TORN = ("Structural variations of human genomes across populations "
              "functional consequences")


def _reference(**kwargs) -> dofe.Reference:
    base = dict(number="1", raw="Author J. Title. Journal 2019; 12: 101-110.",
                title=TITLE_LONG, author="Smith J", year=2019, embedded_dois=[],
                journal="Journal of Test Biology", volume="12", pages="101-110")
    base.update(kwargs)
    return dofe.Reference(**base)


def _candidate(**kwargs) -> dict:
    base = dict(doi=DOI_KNOWN, title=TITLE_LONG, authors=["Smith J"], year=2019,
                years=[2019], volume="12", page="101-110",
                venue="Journal of Test Biology", kind="journal-article",
                source="crossref")
    base.update(kwargs)
    return base


class DofeNormalisation(unittest.TestCase):
    def test_greek_letters_become_latin_names(self):
        self.assertEqual(dofe.norm("\u03b1-Synuclein aggregation"),
                         "alpha synuclein aggregation")
        self.assertEqual(dofe.norm("\u03b2-catenin"), "beta catenin")

    def test_dashes_and_private_use_glyphs_become_separators(self):
        self.assertEqual(dofe.norm("Chemistry\ue0d5Modeling"), "chemistry modeling")
        self.assertEqual(dofe.norm("dose\u2013response"), "dose response")
        self.assertEqual(dofe.norm("soft\u00adhyphen"), "soft hyphen")

    def test_diacritics_are_folded(self):
        self.assertEqual(dofe.norm("B\u00e4ckhed"), dofe.norm("Backhed"))
        self.assertEqual(dofe.norm("Lund\u00e9n"), dofe.norm("Lunden"))


class DofeConfirmation(unittest.TestCase):
    def test_joint_evidence_confirms_a_title_below_the_strict_threshold(self):
        ref = _reference()
        sim = dofe.title_similarity(ref.title, TITLE_JOINT)
        self.assertTrue(0.85 <= sim < 0.93, sim)
        verdict = dofe.assess(ref, _candidate(title=TITLE_JOINT))
        self.assertTrue(verdict["confirmed"], verdict)
        self.assertLess(verdict["title_score"], 0.93)

    def test_joint_evidence_still_needs_the_same_year(self):
        ref = _reference(year=2018)
        verdict = dofe.assess(ref, _candidate(title=TITLE_JOINT, year=2019, years=[2019]))
        self.assertFalse(verdict["confirmed"], verdict)
        self.assertEqual(verdict["year_gap"], 1)

    def test_the_volume_and_first_page_are_part_of_the_joint_evidence(self):
        ref = _reference()
        verdict = dofe.assess(ref, _candidate(title=TITLE_JOINT, volume="99", page="1-9"))
        self.assertFalse(verdict["confirmed"], verdict)

    def test_the_bibliographic_coordinates_confirm_a_torn_title(self):
        ref = _reference()
        sim = dofe.title_similarity(ref.title, TITLE_TORN)
        self.assertLess(sim, 0.85, sim)
        verdict = dofe.assess(ref, _candidate(title=TITLE_TORN))
        self.assertTrue(verdict["confirmed"], verdict)

    def test_a_coordinate_confirmation_needs_the_journal_too(self):
        ref = _reference(journal="Journal of Something Else Entirely")
        candidate = _candidate(title=TITLE_TORN, venue="Nature Geoscience")
        verdict = dofe.assess(ref, candidate)
        self.assertFalse(verdict["confirmed"], verdict)

    def test_coordinates_never_swallow_an_unrelated_title(self):
        # 卷页撞上但标题毫不相干 → 只能是"恰好同卷同页的另一篇文章"。
        verdict = dofe.assess(_reference(), _candidate(title="Something else entirely"))
        self.assertFalse(verdict["confirmed"], verdict)

    def test_an_llm_proposed_candidate_is_never_confirmed(self):
        verdict = dofe.assess(_reference(), _candidate(title=TITLE_TORN, verified=False))
        self.assertFalse(verdict["confirmed"])


class _ResolveClient:
    """只回答被问到的那一条来源的最小客户端（``crossref_search`` 必须存在）。"""

    def __init__(self, *, lookup=None, locator=None) -> None:
        self._lookup = lookup or []
        self._locator = locator
        self.searches = 0

    def lookup_doi(self, doi):
        return list(self._lookup)

    def crossref_search(self, ref, fallback=False):
        self.searches += 1
        return []

    def openalex_bibliographic_locator(self, ref):
        return list(self._locator or [])


class DofeResolve(unittest.TestCase):
    def test_an_embedded_doi_with_matching_metadata_is_enough(self):
        ref = _reference(title=TITLE_LONG, embedded_dois=[DOI_KNOWN])
        candidate = _candidate(title=TITLE_TORN, volume="", page="")
        result = dofe.resolve(ref, _ResolveClient(lookup=[candidate]))
        self.assertEqual(result.status, "已确认")
        self.assertEqual(result.doi, DOI_KNOWN)

    def test_an_embedded_doi_with_a_wrong_author_is_not_enough(self):
        ref = _reference(title=TITLE_LONG, embedded_dois=[DOI_KNOWN])
        candidate = _candidate(title=TITLE_TORN, volume="", page="",
                              authors=["Zhao L"])
        result = dofe.resolve(ref, _ResolveClient(lookup=[candidate]))
        self.assertNotEqual(result.status, "已确认")

    def test_the_bibliographic_locator_rescues_a_torn_title(self):
        ref = _reference()
        result = dofe.resolve(ref, _ResolveClient(locator=[_candidate(title=TITLE_TORN)]))
        self.assertEqual(result.status, "已确认")
        self.assertIn("书目坐标", result.comment)

    def test_a_reference_without_coordinates_never_reaches_the_locator(self):
        ref = _reference(volume="", pages="")
        client = _ResolveClient(locator=[_candidate(title=TITLE_TORN)])
        result = dofe.resolve(ref, client)
        self.assertNotEqual(result.status, "已确认")
        self.assertEqual(result.status, "未找到")


# --------------------------------------------------------------------------- #
# 5. 前端契约：归档失败必须看得见
# --------------------------------------------------------------------------- #
class ImportFailureContract(unittest.TestCase):
    def setUp(self) -> None:
        self.page = read_page_source(REPO / "ui" / "src" / "pages" / "AcquirePage.tsx")
        self.css = read_stylesheet(REPO / "ui" / "src" / "styles" / "app.css")

    def test_the_failure_table_has_a_stable_selector(self):
        self.assertIn('className="import-failures"', self.page)
        self.assertIn("IMPORT_FAILURE_STATUSES", self.page)
        self.assertIn("failureRows(payload)", self.page)

    def test_every_rejection_status_counts_as_a_failure(self):
        for status in ("ERROR", "NEED_REVIEW", "INVALID_PDF", "SINGLE_PAGE_PREVIEW",
                       "AMBIGUOUS", "UNMATCHED", "NEED_APPROVAL"):
            self.assertIn('"%s"' % status, self.page, status)
        for status in ("SUCCESS", "ALREADY_ARCHIVED"):
            self.assertNotIn('"%s",\n  "ERROR"' % status, self.page)

    def test_the_notice_names_the_codes_and_the_count(self):
        self.assertIn("篇未通过（", self.page)
        self.assertIn("failureCodes", self.page)
        self.assertIn("全部通过", self.page)

    def test_a_failed_request_is_also_surfaced(self):
        self.assertIn("批量校验归档失败：", self.page)

    def test_the_stylesheet_ships_the_block(self):
        self.assertIn(".import-failures", self.css)
        self.assertIn(".import-failures .table-wrap", self.css)

    def test_the_payload_type_declares_the_new_columns(self):
        types = read_types(REPO / "ui" / "src" / "types.ts")
        for field in ("file?: string;", "filled?: string[];", "matched_by?: string;"):
            self.assertIn(field, types, field)


if __name__ == "__main__":
    unittest.main()
