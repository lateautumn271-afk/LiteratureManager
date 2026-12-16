"""V4.5 Wave 53：多源快速检索引擎 + 客观质量筛查 + AI 候选服务端验真 + discovery_store 扩展。

全程离线（HTTP 一律注入假 getter，测试进程零网络访问），覆盖：

1. 五源解析（OpenAlex 期刊指标批量补齐 / S2 / Crossref 撤稿 / Europe PMC / PubScholar）
   与单源超时、429、验证码、未知源的严格隔离；
2. 规范化 DOI + 规范化标题双指纹跨源合并（最全字段保留、撤稿逻辑或、来源并集）；
3. 三档软过滤（loose / standard / strict）的精确中文原因、中文期刊公平性、
   过滤绝不删除条目且「通过在前、筛除在后」的排序硬不变量；
4. 撤稿强拦截（永不 confirmed）；AI 幻觉强拦截（永不 confirmed）；
5. AI 验真后用权威元数据补全且保留 AI 立场/理由，AI 低质标记落入软过滤；
6. discovery_store 会话持久化、search_meta 透出、stance / quality_filter 筛选与分页、
   update_row 透传 search_info、老库（无 search_info 列）100% 兼容；
7. 模块行数上限与红线自查（无个人绝对路径、不出现影子库相关调用）。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import time
import types
import unittest
import urllib.parse
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from litman.discovery import search_engine as engine  # noqa: E402
from litman.discovery import search_quality as quality  # noqa: E402
from litman.discovery import search_sources as sources  # noqa: E402
from litman.discovery.cn_sources import (CnQueryState, STATE_CAPTCHA, STATE_LOGIN,  # noqa: E402
                                         STATE_OK)
from litman.discovery.search_parsers import make_hit  # noqa: E402
from litman.pipeline.discovery_store import DiscoverySessionStore  # noqa: E402

NOW_YEAR = time.gmtime().tm_year
ALLOWED_HOSTS = ("api.openalex.org", "api.semanticscholar.org", "api.crossref.org",
                 "www.ebi.ac.uk", "www.pubscholar.cn")


class FakeHttp:
    """按 URL 子串路由的离线假 HTTP；记录调用地址与请求头。"""

    def __init__(self, routes, default=(404, None, "HTTPError")):
        self.routes = list(routes)
        self.default = default
        self.calls: list = []
        self.headers: list = []

    def __call__(self, url, headers=None, timeout=None):
        self.calls.append(url)
        self.headers.append(dict(headers or {}))
        for marker, handler in self.routes:
            if marker in url:
                result = handler(url) if callable(handler) else handler
                if isinstance(result, BaseException):
                    raise result
                return result
        return self.default


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def _oa_work(doi="10.1000/abc", title="Deep learning for clinical diagnosis", *, year=2021,
             cited=30, fwci=2.5, retracted=False, source_id="S1",
             journal="Journal of Medical AI", language="en", type_="article", abstract=None,
             venue_if=None, h_index=None):
    item = {
        "id": "https://openalex.org/W1",
        "doi": ("https://doi.org/" + doi) if doi else None,
        "title": title, "display_name": title, "publication_year": year, "type": type_,
        "language": language, "cited_by_count": cited, "fwci": fwci, "is_retracted": retracted,
        "authorships": [{"author": {"display_name": "Alice Zhang"}},
                        {"author": {"display_name": "Bob Li"}}],
        "primary_location": {"source": {"id": "https://openalex.org/" + source_id,
                                        "display_name": journal}},
        "biblio": {"volume": "12", "issue": "3", "first_page": "100", "last_page": "110"},
    }
    if venue_if is not None or h_index is not None:
        item["summary_stats"] = {"2yr_mean_citedness": venue_if, "h_index": h_index}
    if abstract:
        index: dict = {}
        for position, word in enumerate(abstract.split()):
            index.setdefault(word, []).append(position)
        item["abstract_inverted_index"] = index
    return item


def _s2_paper(doi="10.1000/s2", title="Attention mechanisms in radiology", *, year=2022,
              cited=140, influential=9, venue="Radiology AI", abstract="S2 abstract body",
              types=("JournalArticle",)):
    return {
        "title": title, "year": year, "venue": venue, "citationCount": cited,
        "influentialCitationCount": influential, "abstract": abstract,
        "tldr": {"text": "tl;dr body"},
        "externalIds": {"DOI": doi} if doi else {},
        "publicationTypes": list(types),
        "authors": [{"name": "Carol Wang"}, {"name": "Dan Zhou"}],
    }


def _crossref_item(doi="10.1000/abc", title="Deep learning for clinical diagnosis", *, year=2021,
                   cited=35, journal="Journal of Medical AI", abstract=None, retracted=False):
    item = {
        "DOI": doi, "title": [title],
        "author": [{"family": "Zhang", "given": "Alice"}, {"family": "Li", "given": "Bob"}],
        "issued": {"date-parts": [[year]]}, "container-title": [journal],
        "type": "journal-article", "is-referenced-by-count": cited, "language": "en",
        "volume": "12", "issue": "3", "page": "100-110",
    }
    if abstract:
        item["abstract"] = abstract
    if retracted:
        item["update-to"] = [{"type": "retraction", "DOI": doi}]
    return item


def _epmc_item(doi="10.1000/epmc", title="Neural networks for pathology", *, year=2022,
               cited=20, journal="Pathology AI", abstract="EPMC abstract body"):
    return {
        "id": "P1", "source": "MED", "doi": doi, "title": title,
        "authorString": "Wang C, Zhou D", "pubYear": str(year),
        "journalInfo": {"journal": {"title": journal}, "volume": "8", "issue": "2"},
        "citedByCount": cited, "abstractText": abstract,
        "pubTypeList": {"pubType": ["journal article"]}, "pageInfo": "10-20", "language": "eng",
    }


def _quick_routes(now_year=NOW_YEAR):
    return [
        ("api.openalex.org/sources?", (200, {"results": [
            {"id": "https://openalex.org/S1",
             "summary_stats": {"2yr_mean_citedness": 5.0, "h_index": 90}},
            {"id": "https://openalex.org/S2",
             "summary_stats": {"2yr_mean_citedness": 1.5, "h_index": 20}},
        ]}, "")),
        ("api.openalex.org/works", (200, {"results": [
            _oa_work("10.1000/ok", "Deep learning for clinical diagnosis",
                     cited=120, fwci=3.2, source_id="S1"),
            _oa_work("10.1000/retracted", "Retracted clinical trial analysis",
                     cited=500, fwci=6.0, retracted=True, source_id="S1"),
            _oa_work("10.1000/thesis", "A doctoral dissertation on deep learning",
                     cited=0, fwci=0.2, type_="dissertation", year=2015, source_id="S2"),
            _oa_work("10.1000/old-low", "Early shallow models in diagnosis",
                     cited=2, fwci=0.2, year=2008, source_id="S2"),
            _oa_work("10.1000/recent", "Deep learning frontiers in diagnosis",
                     cited=1, fwci=0.1, year=now_year, source_id="S2"),
        ]}, "")),
        ("api.semanticscholar.org", (200, {"data": [
            _s2_paper("10.1000/review", "A systematic review of deep learning in medicine",
                      year=2019, cited=60, influential=12, types=("Review",)),
        ]}, "")),
        ("api.crossref.org/works", (200, {"message": {"items": [
            _crossref_item("10.1000/ok", "Deep learning for clinical diagnosis", cited=150,
                           abstract="A much longer crossref abstract with methods, cohorts "
                                    "and detailed results."),
        ]}}, "")),
        ("www.ebi.ac.uk", (200, {"resultList": {"result": [
            _epmc_item("10.1000/epmc", "Neural networks for pathology", year=2020, cited=20),
        ]}}, "")),
    ]


def _ai_routes():
    oa_real = _oa_work("10.1000/real", "Deep learning for clinical diagnosis", cited=90,
                       fwci=3.5, venue_if=5.0, h_index=85,
                       abstract="Long abstract text about clinical deep learning")
    oa_retracted = _oa_work("10.1000/retracted", "Retracted clinical trial analysis",
                            cited=200, fwci=2.0, retracted=True, venue_if=3.0, h_index=40)
    return [
        ("api.openalex.org/works/doi:10.1000/real", (200, oa_real, "")),
        ("api.openalex.org/works/doi:10.1000/retracted", (200, oa_retracted, "")),
        ("api.openalex.org/works/doi:", (404, None, "HTTPError")),
        ("api.crossref.org/works/10.1000/real", (200, {"message": _crossref_item(
            "10.1000/real", "Deep learning for clinical diagnosis", cited=150,
            abstract="Crossref abstract that is longer than the openalex abstract text "
                     "about clinical deep learning.")}, "")),
        ("api.crossref.org/works/", (404, None, "HTTPError")),
        ("api.openalex.org/works?", (200, {"results": []}, "")),
        ("api.crossref.org/works?", (200, {"message": {"items": []}}, "")),
        ("api.openalex.org/sources?", (200, {"results": []}, "")),
    ]


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = DiscoverySessionStore(self.tmp.name)


# --------------------------------------------------------------------------- #
# 1. 五源解析与隔离
# --------------------------------------------------------------------------- #
class SourceSearchTests(unittest.TestCase):
    def test_openalex_parses_filters_and_batches_venue_metrics(self):
        params = engine.SearchParams(query="deep learning", author="Zhang", journal="Nature",
                                     year_from=2020, year_to=2024, target_count=20)
        fake = FakeHttp([
            ("api.openalex.org/sources?search=Nature", (200, {"results": [
                {"id": "https://openalex.org/S99", "display_name": "Nature"}]}, "")),
            ("api.openalex.org/sources?", (200, {"results": [
                {"id": "https://openalex.org/S99",
                 "summary_stats": {"2yr_mean_citedness": 8.5, "h_index": 300}},
            ]}, "")),
            ("api.openalex.org/works?", (200, {"results": [
                _oa_work("10.1000/oa1", "Deep learning one", cited=42, fwci=4.0, source_id="S99"),
                _oa_work("10.1000/oa2", "Deep learning two", cited=7, fwci=None,
                         source_id="S99", abstract="alpha beta gamma"),
            ]}, "")),
        ])
        hits, status = sources.search_openalex(params, http_get=fake)
        self.assertEqual(status.status, sources.STATUS_OK)
        self.assertEqual(status.count, 2)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0]["journal"], "Journal of Medical AI")
        self.assertEqual(hits[0]["authors"], ["Alice Zhang", "Bob Li"])
        self.assertEqual(hits[0]["year"], 2021)
        self.assertEqual(hits[0]["type"], "article")
        self.assertEqual(hits[0]["language"], "en")
        self.assertEqual(hits[0]["venue_if"], 8.5)
        self.assertEqual(hits[0]["h_index"], 300)
        self.assertEqual(hits[1]["abstract"], "alpha beta gamma")
        self.assertTrue(all("_oa_sid" not in hit for hit in hits))
        works_url = [url for url in fake.calls if "/works?" in url][0]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(works_url).query)
        self.assertEqual(query["filter"][0], "from_publication_date:2020-01-01,"
                         "to_publication_date:2024-12-31,type:article|review,"
                         "raw_author_name.search:Zhang,primary_location.source.id:S99")
        venue_urls = [url for url in fake.calls if "/sources?filter=" in url]
        self.assertEqual(len(venue_urls), 1)
        self.assertIn("openalex:S99", urllib.parse.unquote(venue_urls[0]))

    def test_semantic_scholar_parses_fields_and_optional_api_key(self):
        fake = FakeHttp([("api.semanticscholar.org", (200, {"data": [
            _s2_paper("10.1000/s2x", "Attention in radiology", cited=88, influential=11,
                      types=("JournalArticle", "Review")),
        ]}, ""))])
        old = os.environ.get("S2_API_KEY")
        os.environ["S2_API_KEY"] = "test-key-not-a-secret"
        try:
            hits, status = sources.search_semantic_scholar(
                engine.SearchParams(query="attention", year_from=2020, year_to=2023),
                http_get=fake)
        finally:
            if old is None:
                os.environ.pop("S2_API_KEY", None)
            else:
                os.environ["S2_API_KEY"] = old
        self.assertEqual(status.status, sources.STATUS_OK)
        hit = hits[0]
        self.assertEqual(hit["doi"], "10.1000/s2x")
        self.assertEqual(hit["type"], "review")
        self.assertEqual(hit["influential_citations"], 11)
        self.assertEqual(hit["abstract"], "S2 abstract body")
        self.assertEqual(hit["year"], 2022)
        self.assertEqual(hit["journal"], "Radiology AI")
        self.assertEqual(fake.headers[0].get("x-api-key"), "test-key-not-a-secret")

    def test_crossref_parses_and_detects_retraction_markers(self):
        fake = FakeHttp([("api.crossref.org/works", (200, {"message": {"items": [
            _crossref_item("10.1000/cr1", "A crossref paper", cited=22,
                           abstract="<jats:p>Clean JATS abstract.</jats:p>"),
            _crossref_item("10.1000/cr2", "A retracted paper", retracted=True),
        ]}}, ""))])
        hits, status = sources.search_crossref(
            engine.SearchParams(query="paper", author="Zhang", journal="Nature"), http_get=fake)
        self.assertEqual(status.status, sources.STATUS_OK)
        self.assertEqual(hits[0]["doi"], "10.1000/cr1")
        self.assertEqual(hits[0]["title"], "A crossref paper")
        self.assertEqual(hits[0]["authors"], ["Alice Zhang", "Bob Li"])
        self.assertEqual(hits[0]["year"], 2021)
        self.assertEqual(hits[0]["journal"], "Journal of Medical AI")
        self.assertEqual(hits[0]["cited_by_count"], 22)
        self.assertEqual(hits[0]["abstract"], "Clean JATS abstract.")
        self.assertFalse(hits[0]["is_retracted"])
        self.assertTrue(hits[1]["is_retracted"])
        crossref_url = fake.calls[0]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(crossref_url).query)
        self.assertEqual(query["query.author"], ["Zhang"])
        self.assertEqual(query["query.container-title"], ["Nature"])
        self.assertEqual(query["filter"], ["type:journal-article"])

    def test_europepmc_parses_core_fields(self):
        fake = FakeHttp([("www.ebi.ac.uk", (200, {"resultList": {"result": [
            _epmc_item("10.1000/epmc1", "Neural networks for pathology", year=2022, cited=31,
                       abstract="EPMC abstract body"),
        ]}}, ""))])
        hits, status = sources.search_europepmc(
            engine.SearchParams(query="neural networks", year_from=2020, year_to=2022),
            http_get=fake)
        self.assertEqual(status.status, sources.STATUS_OK)
        self.assertEqual(hits[0]["doi"], "10.1000/epmc1")
        self.assertEqual(hits[0]["journal"], "Pathology AI")
        self.assertEqual(hits[0]["cited_by_count"], 31)
        self.assertEqual(hits[0]["abstract"], "EPMC abstract body")
        epmc_url = fake.calls[0]
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(epmc_url).query)
        self.assertIn('FIRST_PDATE:[2020-01-01 TO 2022-12-31]', query["query"][0])

    def test_pubscholar_language_guard_and_state_mapping(self):
        english = engine.SearchParams(query="deep learning", language="bilingual")
        skipped, status = sources.search_pubscholar(english)
        self.assertEqual(status.status, sources.STATUS_SKIPPED)
        self.assertEqual(skipped, [])

        en_only = engine.SearchParams(query="人工智能", language="en")
        _hits, status = sources.search_pubscholar(en_only, client=types.SimpleNamespace(
            search=lambda *a, **k: self.fail("语言设置不该触发 PubScholar 请求")))
        self.assertEqual(status.status, sources.STATUS_SKIPPED)
        self.assertIn("语言", status.detail)

        params = engine.SearchParams(query="人工智能", language="zh")
        captcha_client = types.SimpleNamespace(
            last_state=CnQueryState(source="pubscholar", code=STATE_CAPTCHA, detail="验证码"),
            search=lambda *a, **k: [])
        _hits, status = sources.search_pubscholar(params, client=captcha_client)
        self.assertEqual(status.status, sources.STATUS_CAPTCHA)
        self.assertEqual(status.detail, "验证码")

        login_client = types.SimpleNamespace(
            last_state=CnQueryState(source="pubscholar", code=STATE_LOGIN, detail="请先登录"),
            search=lambda *a, **k: [])
        _hits, status = sources.search_pubscholar(params, client=login_client)
        self.assertEqual(status.status, sources.STATUS_CAPTCHA)
        self.assertIn("需要登录", status.detail)

        candidate = types.SimpleNamespace(
            pubscholar_id="PS-9", doi=None, title="人工智能综述", authors=("张三",), year=2024,
            journal="计算机学报", detail_url="https://www.pubscholar.cn/paper/PS-9",
            volume="", issue="", pages="")
        ok_client = types.SimpleNamespace(
            last_state=CnQueryState(source="pubscholar", code=STATE_OK, candidates=1),
            search=lambda *a, **k: [candidate])
        hits, status = sources.search_pubscholar(params, client=ok_client)
        self.assertEqual(status.status, sources.STATUS_OK)
        self.assertEqual(hits[0]["title"], "人工智能综述")
        self.assertEqual(hits[0]["external_ids"], {"pubscholar": "PS-9"})
        self.assertEqual(hits[0]["language"], "zh")
        self.assertEqual(hits[0]["doi"], None)

    def test_unknown_source_and_single_source_failures_are_isolated(self):
        params = engine.SearchParams(query="deep learning", author="Zhang", journal="",
                                     sources=["openalex", "crossref", "semantic_scholar",
                                              "europepmc"])
        events: list = []
        fake = FakeHttp([
            ("api.openalex.org/works", (200, {"results": [
                _oa_work("10.1000/ok1", "Deep learning for clinical diagnosis",
                         venue_if=4.0, h_index=70)]}, "")),
            ("api.crossref.org/works", (429, None, "HTTPError")),
            ("api.semanticscholar.org", TimeoutError("timed out")),
            ("www.ebi.ac.uk", (200, "请完成安全验证后继续", "")),
        ])
        hits, statuses = sources.search_all_sources(params, http_get=fake,
                                                    progress_cb=events.append)
        self.assertEqual(len(hits), 1)
        self.assertEqual(statuses["openalex"].status, sources.STATUS_OK)
        self.assertTrue(statuses["openalex"].ok)
        self.assertEqual(statuses["crossref"].status, sources.STATUS_RATE_LIMITED)
        self.assertEqual(statuses["crossref"].http_status, 429)
        self.assertEqual(statuses["semantic_scholar"].status, sources.STATUS_TIMEOUT)
        self.assertEqual(statuses["europepmc"].status, sources.STATUS_CAPTCHA)
        self.assertEqual(statuses["europepmc"].detail.count("不绕过"), 1)
        self.assertEqual(len(events), 4)
        self.assertEqual([event["done"] for event in events], [1, 2, 3, 4])
        self.assertTrue(all(event["phase"] == "source" for event in events))
        self.assertEqual({event["source"] for event in events},
                         {"openalex", "crossref", "semantic_scholar", "europepmc"})
        unknown = types.SimpleNamespace(**dict(params.to_dict(), sources=["nope"]))
        hits, statuses = sources.search_all_sources(unknown)
        self.assertEqual(hits, [])
        self.assertEqual(statuses["nope"].status, sources.STATUS_SKIPPED)
        self.assertIn("未知检索源", statuses["nope"].detail)


# --------------------------------------------------------------------------- #
# 2. 合并与质量
# --------------------------------------------------------------------------- #
class MergeAndQualityTests(unittest.TestCase):
    def test_merge_by_doi_keeps_richest_fields_and_unions_sources(self):
        a = make_hit("openalex", doi="https://doi.org/10.1000/Mix", title="Mixed Case Title",
                     year=2020, journal="J1", abstract="short", cited_by_count=50,
                     venue_if=3.0, h_index=40, external_ids={"pubscholar": "PS-1"})
        a["_oa_sid"] = "S1"
        b = make_hit("crossref", doi="10.1000/mix", title="Mixed Case Title",
                     year=2020, journal="Journal One Longer", cited_by_count=80, fwci=2.5,
                     venue_if=5.5, is_retracted=True, abstract="a much longer abstract body",
                     external_ids={"cnki": "CNKI-9"})
        c = make_hit("semantic_scholar", doi="10.1000/mix", title="Mixed Case Title",
                     cited_by_count=70, influential_citations=14, h_index=99,
                     authors=["Alice Zhang", "Bob Li"])
        merged = quality.merge_hits([a, b, c])
        self.assertEqual(len(merged), 1)
        row = merged[0]
        self.assertEqual(row["doi"], "10.1000/mix")
        self.assertEqual(row["abstract"], "a much longer abstract body")
        self.assertEqual(row["journal"], "Journal One Longer")
        self.assertEqual(row["venue_if"], 5.5)
        self.assertEqual(row["h_index"], 99)
        self.assertEqual(row["fwci"], 2.5)
        self.assertEqual(row["cited_by_count"], 80)
        self.assertEqual(row["influential_citations"], 14)
        self.assertTrue(row["is_retracted"])
        self.assertEqual(row["search_sources"], ["openalex", "crossref", "semantic_scholar"])
        self.assertEqual(row["external_ids"], {"pubscholar": "PS-1", "cnki": "CNKI-9"})
        self.assertEqual(row["authors"], ["Alice Zhang", "Bob Li"])
        self.assertNotIn("_oa_sid", row)

    def test_merge_by_normalized_title_when_doi_missing(self):
        a = make_hit("openalex", doi=None, title="Deep Learning: A Survey", year=2021,
                     cited_by_count=10, journal="J1")
        b = make_hit("crossref", doi="", title="deep learning — a survey!", year=2021,
                     cited_by_count=30, journal="Journal One", abstract="longer abstract text")
        c = make_hit("crossref", doi="10.1000/other", title="Unrelated paper", year=2019)
        merged = quality.merge_hits([a, b, c])
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["search_sources"], ["openalex", "crossref"])
        self.assertEqual(merged[0]["cited_by_count"], 30)
        self.assertEqual(merged[0]["abstract"], "longer abstract text")
        self.assertEqual(merged[1]["doi"], "10.1000/other")

    def test_merge_ignores_blank_entries(self):
        merged = quality.merge_hits([{}, {"title": "   "}, {"doi": None, "title": ""},
                                     make_hit("openalex", doi="10.1000/x", title="X paper title")])
        self.assertEqual(len(merged), 1)

    def test_loose_tier_only_filters_retracted(self):
        retracted = {"doi": "10.1000/r", "title": "Retracted", "is_retracted": True,
                     "venue_if": 20.0, "cited_by_count": 900}
        low = {"title": "Low impact old paper", "year": 2001, "cited_by_count": 0,
               "type": "article", "journal": "J"}
        thesis = {"title": "A thesis", "type": "dissertation", "year": 2020}
        filtered, reason = quality.evaluate_quality(retracted, "loose", now_year=NOW_YEAR)
        self.assertTrue(filtered)
        self.assertEqual(reason, "已撤稿")
        self.assertEqual(quality.evaluate_quality(low, "loose", now_year=NOW_YEAR), (False, ""))
        self.assertEqual(quality.evaluate_quality(thesis, "loose", now_year=NOW_YEAR), (False, ""))

    def test_standard_tier_thresholds_and_reasons(self):
        cases_pass = [
            {"title": "A", "venue_if": 2.0, "year": 2010},
            {"title": "B", "fwci": 1.0, "year": 2010},
            {"title": "C", "cited_by_count": 15, "year": 2010},
            {"title": "D", "influential_citations": 3, "year": 2010},
            {"title": "E", "year": NOW_YEAR - 1, "journal": "Nature", "cited_by_count": 0},
            {"title": "F", "year": 2010, "journal": "计算机学报", "language": "zh"},
            {"title": "中文论文标题", "year": 2010, "journal": "软件学报", "cited_by_count": 0},
        ]
        for hit in cases_pass:
            filtered, reason = quality.evaluate_quality(hit, "standard", now_year=NOW_YEAR)
            self.assertFalse(filtered, hit)
            self.assertEqual(reason, "", hit)
        cases_filter = [
            ({"title": "R", "is_retracted": True, "venue_if": 30.0}, "已撤稿"),
            ({"title": "T", "type": "dissertation", "venue_if": 30.0}, "学位论文或非研究正文"),
            ({"title": "E", "type": "editorial", "cited_by_count": 100}, "学位论文或非研究正文"),
            ({"title": "P", "type": "paratext", "venue_if": 10.0}, "学位论文或非研究正文"),
            ({"title": "L", "type": "letter", "fwci": 5.0}, "学位论文或非研究正文"),
            ({"title": "D", "type": "dataset", "cited_by_count": 50}, "学位论文或非研究正文"),
            ({"title": "Old low impact paper", "year": 2008, "journal": "J",
              "venue_if": 1.9, "fwci": 0.9, "cited_by_count": 14,
              "influential_citations": 2}, "影响指标低于标准门槛"),
            ({"title": "Old preprint", "year": NOW_YEAR, "journal": "arXiv",
              "type": "preprint", "cited_by_count": 0}, "影响指标低于标准门槛"),
        ]
        for hit, expected in cases_filter:
            filtered, reason = quality.evaluate_quality(hit, "standard", now_year=NOW_YEAR)
            self.assertTrue(filtered, hit)
            self.assertEqual(reason, expected, hit)

    def test_standard_chinese_fairness_does_not_apply_to_strict(self):
        cn_low = {"title": "中文低指标论文", "year": 2010, "journal": "计算机学报",
                  "language": "zh", "cited_by_count": 2}
        self.assertEqual(quality.evaluate_quality(cn_low, "standard", now_year=NOW_YEAR),
                         (False, ""))
        self.assertEqual(quality.evaluate_quality(cn_low, "strict", now_year=NOW_YEAR),
                         (True, "未达到严选高影响门槛"))

    def test_strict_tier_high_impact_thresholds(self):
        for hit in ({"venue_if": 6.0}, {"fwci": 2.0}, {"cited_by_count": 80},
                    {"influential_citations": 10},
                    {"venue_if": 6.0, "year": NOW_YEAR - 1, "journal": "Nature"}):
            hit = dict(hit, title="Strict pass")
            filtered, reason = quality.evaluate_quality(hit, "strict", now_year=NOW_YEAR)
            self.assertFalse(filtered, hit)
            self.assertEqual(reason, "")
        below = {"title": "Below strict", "venue_if": 5.9, "fwci": 1.9, "cited_by_count": 79,
                 "influential_citations": 9, "year": NOW_YEAR - 1, "journal": "Nature"}
        self.assertEqual(quality.evaluate_quality(below, "strict", now_year=NOW_YEAR),
                         (True, "未达到严选高影响门槛"))
        self.assertEqual(quality.evaluate_quality(dict(below, is_retracted=True), "strict",
                                                  now_year=NOW_YEAR), (True, "已撤稿"))
        self.assertEqual(quality.evaluate_quality(dict(below, type="dissertation"), "strict",
                                                  now_year=NOW_YEAR),
                         (True, "学位论文或非研究正文"))

    def test_quality_score_is_bounded_and_monotonic(self):
        self.assertEqual(quality.quality_score({"title": "R", "is_retracted": True,
                                                "cited_by_count": 5000, "venue_if": 50}), 0)
        weak = {"title": "W", "year": 2001, "cited_by_count": 0}
        strong = {"title": "S", "year": NOW_YEAR - 1, "cited_by_count": 300, "fwci": 4.0,
                  "venue_if": 10.0, "h_index": 120, "abstract": "abs", "journal": "Nature AI",
                  "doi": "10.1000/strong"}
        weak_score, strong_score = quality.quality_score(weak), quality.quality_score(strong)
        self.assertGreaterEqual(weak_score, 0)
        self.assertLessEqual(strong_score, 100)
        self.assertGreater(strong_score, weak_score)
        self.assertGreater(strong_score, 50)

    def test_rank_hits_never_drops_filtered_and_orders_passed_first(self):
        hits = [
            {"title": "Low old paper", "year": 2005, "cited_by_count": 0, "type": "article",
             "journal": "J"},
            {"title": "Retracted famous paper", "is_retracted": True, "cited_by_count": 900},
            {"title": "Strong deep learning paper", "year": 2021, "venue_if": 8.0,
             "cited_by_count": 150, "fwci": 3.0, "journal": "Nature AI"},
            {"title": "Deep learning recent paper", "year": NOW_YEAR - 1, "journal": "AI Journal",
             "cited_by_count": 0},
        ]
        ranked = quality.rank_hits(hits, "deep learning", tier="standard", now_year=NOW_YEAR)
        self.assertEqual(len(ranked), 4)
        flags = [row["quality_filtered"] for row in ranked]
        self.assertEqual(flags, [False, False, True, True])
        for row in ranked:
            self.assertIn("quality_score", row)
            self.assertIn("quality_filter_reason", row)
            self.assertFalse(row["quality_filtered"] and not row["quality_filter_reason"])
        passed = [row for row in ranked if not row["quality_filtered"]]
        self.assertEqual(passed[0]["title"], "Strong deep learning paper")
        self.assertTrue(all(row["quality_filter_reason"] == "" for row in passed))
        self.assertEqual(quality.rank_hits([], "x"), [])
        self.assertEqual({row["quality_filter_reason"] for row in ranked[2:]},
                         {"已撤稿", "影响指标低于标准门槛"})


# --------------------------------------------------------------------------- #
# 3. 快速检索（含会话落盘与筛选）
# --------------------------------------------------------------------------- #
class QuickSearchTests(_StoreCase):
    def _run(self, **kwargs):
        params = engine.SearchParams(query="deep learning", **kwargs)
        fake = FakeHttp(_quick_routes())
        events: list = []
        result = engine.run_quick_search(params, store=self.store, http_get=fake,
                                         progress_cb=events.append)
        return params, fake, events, result

    def test_quick_search_merges_persists_and_exposes_meta(self):
        params, fake, events, result = self._run()
        self.assertTrue(result["ok"])
        self.assertEqual(result["cnki_query"], "SU%='deep learning'")
        session = result["session"]
        self.assertEqual(session["input_kind"], "search")
        self.assertTrue(session["source_name"].startswith("文献检索：deep learning"))
        self.assertFalse(session["resumable"])
        self.assertEqual(session["search_meta"]["mode"], "quick")
        self.assertEqual(session["search_meta"]["query"], "deep learning")
        self.assertEqual(session["search_meta"]["quality_tier"], "standard")
        self.assertEqual(session["options"]["search_params"]["query"], "deep learning")
        self.assertEqual(session["options"]["search_params"]["sources"],
                         list(sources.SOURCE_NAMES))
        self.assertEqual(result["stats"], {"raw": 8, "merged": 7, "returned": 7,
                                           "passed": 4, "filtered": 3, "truncated": 0})
        self.assertEqual(session["search_meta"]["quality_counts"],
                         {"total": 7, "passed": 4, "filtered": 3, "retracted": 1})
        self.assertEqual(session["search_meta"]["stance_counts"],
                         {"seminal": 2, "review": 1, "support": 0, "oppose": 0,
                          "recent": 1, "none": 3})
        self.assertEqual(session["search_meta"]["sources"]["openalex"]["status"], "ok")
        self.assertEqual(session["search_meta"]["sources"]["pubscholar"]["status"], "skipped")
        self.assertTrue(session["search_meta"]["generated_at"])
        self.assertEqual(len(events), 5)
        self.assertTrue(all(event["phase"] == "source" for event in events))
        self.assertEqual([event["done"] for event in events], [1, 2, 3, 4, 5])
        for url in fake.calls:
            self.assertTrue(url.startswith("https://"), url)
            self.assertTrue(urllib.parse.urlsplit(url).hostname in ALLOWED_HOSTS, url)

    def test_quick_rows_have_expected_status_and_search_info(self):
        _params, _fake, _events, result = self._run()
        rows = {row["doi"]: row for row in
                self.store.query_rows(result["session_id"])["rows"]}
        self.assertEqual(len(rows), 7)
        merged = rows["10.1000/ok"]
        self.assertEqual(merged["confirmation_status"], "confirmed")
        self.assertEqual(merged["tier"], "DIRECT")
        self.assertEqual(merged["decided_by"], "direct_doi")
        self.assertEqual(merged["title"], "Deep learning for clinical diagnosis")
        self.assertEqual(merged["year"], 2021)
        self.assertEqual(merged["journal"], "Journal of Medical AI")
        info = merged["search_info"]
        self.assertEqual(info["search_sources"], ["openalex", "crossref"])
        self.assertEqual(info["stance"], "seminal")
        self.assertFalse(info["quality_filtered"])
        self.assertEqual(info["quality_filter_reason"], "")
        self.assertTrue(info["verified_by"] == "openalex+crossref")
        self.assertEqual(info["cited_by_count"], 150)
        self.assertEqual(info["venue_if"], 5.0)
        self.assertEqual(info["fwci"], 3.2)
        self.assertIn("crossref abstract", info["abstract_snippet"])
        self.assertGreater(info["quality_score"], 0)

        retracted = rows["10.1000/retracted"]["search_info"]
        self.assertNotEqual(rows["10.1000/retracted"]["confirmation_status"], "confirmed")
        self.assertEqual(rows["10.1000/retracted"]["tier"], "C")
        self.assertTrue(retracted["is_retracted"])
        self.assertTrue(retracted["quality_filtered"])
        self.assertEqual(retracted["quality_filter_reason"], "已撤稿")
        self.assertEqual(retracted["quality_score"], 0)

        thesis = rows["10.1000/thesis"]
        self.assertEqual(thesis["search_info"]["quality_filter_reason"],
                         "学位论文或非研究正文")
        self.assertEqual(thesis["doc_type"], "THESIS")
        self.assertEqual(rows["10.1000/old-low"]["search_info"]["quality_filter_reason"],
                         "影响指标低于标准门槛")
        self.assertEqual(rows["10.1000/recent"]["search_info"]["stance"], "recent")
        self.assertFalse(rows["10.1000/recent"]["search_info"]["quality_filtered"])
        self.assertEqual(rows["10.1000/review"]["search_info"]["stance"], "review")
        self.assertEqual(rows["10.1000/epmc"]["search_info"]["stance"], "")

    def test_quick_query_rows_stance_quality_filters_and_paging(self):
        _params, _fake, _events, result = self._run()
        sid = result["session_id"]
        self.assertEqual(self.store.query_rows(sid)["total"], 7)
        self.assertEqual(self.store.query_rows(sid, quality_filter="all")["total"], 7)
        passed = self.store.query_rows(sid, quality_filter="passed")
        self.assertEqual(passed["total"], 4)
        self.assertTrue(all(not row["search_info"]["quality_filtered"]
                            for row in passed["rows"]))
        filtered = self.store.query_rows(sid, quality_filter="filtered")
        self.assertEqual(filtered["total"], 3)
        self.assertTrue(all(row["search_info"]["quality_filtered"] for row in filtered["rows"]))
        recent = self.store.query_rows(sid, stance="recent")
        self.assertEqual(recent["total"], 1)
        self.assertEqual(recent["rows"][0]["doi"], "10.1000/recent")
        self.assertEqual(self.store.query_rows(sid, stance="review")["total"], 1)
        self.assertEqual(self.store.query_rows(sid, stance="support")["total"], 0)
        page1 = self.store.query_rows(sid, limit=2, offset=0)
        page2 = self.store.query_rows(sid, limit=2, offset=2)
        self.assertEqual(page1["total"], 7)
        self.assertEqual(len(page1["rows"]), 2)
        self.assertEqual(len(page2["rows"]), 2)
        self.assertNotEqual([r["row_id"] for r in page1["rows"]],
                            [r["row_id"] for r in page2["rows"]])
        combo = self.store.query_rows(sid, quality_filter="passed", limit=2, offset=0)
        self.assertEqual(combo["total"], 4)
        self.assertEqual(len(combo["rows"]), 2)
        with self.assertRaises(ValueError):
            self.store.query_rows(sid, quality_filter="bogus")

    def test_quick_target_count_truncates_passed_but_keeps_filtered_visible(self):
        params = engine.SearchParams(query="deep learning", target_count=1)
        result = engine.run_quick_search(params, store=self.store,
                                         http_get=FakeHttp(_quick_routes()))
        self.assertEqual(result["stats"]["passed"], 4)
        self.assertEqual(result["stats"]["truncated"], 3)
        self.assertEqual(result["stats"]["returned"], 4)
        sid = result["session_id"]
        self.assertEqual(self.store.query_rows(sid, quality_filter="passed")["total"], 1)
        self.assertEqual(self.store.query_rows(sid, quality_filter="filtered")["total"], 3)

    def test_quick_search_chinese_pubscholar_article_rules(self):
        body = json.dumps({"data": [
            {"id": "PS-001", "title": "人工智能驱动的医学影像分析", "author": "张三;李四",
             "year": "2023", "journal": "计算机学报",
             "url": "https://www.pubscholar.cn/paper/PS-001"},
            {"id": "PS-002", "title": "无刊名的中文条目", "author": "王五", "year": "2024",
             "url": "https://www.pubscholar.cn/paper/PS-002"},
        ]}, ensure_ascii=False)
        fake = FakeHttp([("www.pubscholar.cn/search", (200, body.encode("utf-8"), ""))])
        params = engine.SearchParams(query="人工智能", language="zh", sources=["pubscholar"],
                                     quality_tier="standard")
        result = engine.run_quick_search(params, store=self.store, http_get=fake,
                                         now_year=NOW_YEAR)
        sid = result["session_id"]
        rows = self.store.query_rows(sid)["rows"]
        self.assertEqual(len(rows), 2)
        by_title = {row["title"]: row for row in rows}
        journal_row = by_title["人工智能驱动的医学影像分析"]
        self.assertIsNone(journal_row["doi"])
        self.assertEqual(journal_row["confirmation_status"], "confirmed")
        self.assertEqual(journal_row["tier"], "A")
        self.assertEqual(journal_row["decided_by"], "auto")
        self.assertEqual(journal_row["external_ids"].get("pubscholar"), "PS-001")
        self.assertIn("PS-001", journal_row["work_key"])
        self.assertEqual(journal_row["journal"], "计算机学报")
        self.assertEqual(journal_row["doc_type"], "JOURNAL")
        self.assertFalse(journal_row["search_info"]["quality_filtered"])
        self.assertEqual(journal_row["search_info"]["search_sources"], ["pubscholar"])

        no_journal = by_title["无刊名的中文条目"]
        self.assertEqual(no_journal["confirmation_status"], "review")
        self.assertEqual(no_journal["tier"], "C")
        self.assertTrue(no_journal["search_info"]["quality_filtered"])
        self.assertEqual(no_journal["search_info"]["quality_filter_reason"],
                         "影响指标低于标准门槛")
        self.assertEqual(result["search_meta"]["sources"]["pubscholar"]["status"], "ok")

    def test_update_row_passes_search_info_through(self):
        _params, _fake, _events, result = self._run()
        sid = result["session_id"]
        first = self.store.query_rows(sid, limit=1)["rows"][0]
        before_score = first["search_info"]["quality_score"]
        updated = self.store.update_row(sid, first["row_id"],
                                        {"search_info": {"ai_reason": "人工补充",
                                                         "stance": "support"}})
        info = updated["row"]["search_info"]
        self.assertEqual(info["ai_reason"], "人工补充")
        self.assertEqual(info["stance"], "support")
        self.assertEqual(info["quality_score"], before_score)
        self.assertIn(first["row_id"],
                      [row["row_id"] for row in self.store.query_rows(sid, stance="support")["rows"]])


# --------------------------------------------------------------------------- #
# 4. AI 候选服务端验真
# --------------------------------------------------------------------------- #
class AiVerifyTests(_StoreCase):
    def test_ai_verify_fills_metadata_keeps_stance_and_blocks_bad_items(self):
        params = engine.SearchParams(query="deep learning", mode="ai")
        parsed_ai = {
            "summary": "AI 综述摘要：深度学习在临床诊断中的应用。",
            "cnki_query": "SU%='deep learning'",
            "items": [
                {"title": "Deep learning for clinical diagnosis", "doi": "10.1000/real",
                 "year": 2021, "authors": ["Alice Zhang"], "stance": "综述",
                 "ai_reason": "领域奠基综述"},
                {"title": "Fabricated Quantum Sock Paper", "doi": "10.9999/fake.2024.001",
                 "year": 2024, "authors": ["Ghost Author"], "stance": "支持",
                 "ai_reason": "声称支持但不存在"},
                {"title": "Retracted clinical trial analysis", "doi": "10.1000/retracted",
                 "year": 2021, "authors": ["Alice Zhang"], "stance": "oppose",
                 "ai_reason": "被撤稿试验"},
            ],
        }
        fake = FakeHttp(_ai_routes())
        events: list = []
        result = engine.verify_ai_search_result(parsed_ai, params, store=self.store,
                                                http_get=fake, progress_cb=events.append,
                                                now_year=NOW_YEAR)
        session = result["session"]
        self.assertEqual(session["input_kind"], "search_ai")
        self.assertTrue(session["source_name"].startswith("AI 文献检索："))
        meta = session["search_meta"]
        self.assertEqual(meta["mode"], "ai")
        self.assertEqual(meta["summary"], "AI 综述摘要：深度学习在临床诊断中的应用。")
        self.assertEqual(meta["cnki_query"], "SU%='deep learning'")
        self.assertEqual(meta["quality_tier"], "standard")
        self.assertEqual(meta["stance_counts"],
                         {"seminal": 0, "review": 1, "support": 1, "oppose": 1,
                          "recent": 0, "none": 0})
        self.assertEqual(meta["quality_counts"],
                         {"total": 3, "passed": 1, "filtered": 2, "retracted": 1})
        self.assertEqual(meta["verified_counts"], {"verified": 2, "unverified": 1})
        self.assertEqual(result["stats"]["items"], 3)
        self.assertTrue(meta["generated_at"])
        self.assertEqual(result["cnki_query"], "SU%='deep learning'")

        rows = self.store.query_rows(result["session_id"])["rows"]
        self.assertEqual(len(rows), 3)
        verified, hallucinated, retracted = rows
        self.assertEqual(verified["doi"], "10.1000/real")
        self.assertEqual(verified["confirmation_status"], "confirmed")
        self.assertEqual(verified["tier"], "DIRECT")
        self.assertEqual(verified["journal"], "Journal of Medical AI")
        self.assertEqual(verified["year"], 2021)
        vinfo = verified["search_info"]
        self.assertEqual(vinfo["stance"], "review")
        self.assertEqual(vinfo["ai_reason"], "领域奠基综述")
        self.assertEqual(vinfo["verified_by"], "openalex+crossref")
        self.assertEqual(vinfo["venue_if"], 5.0)
        self.assertEqual(vinfo["fwci"], 3.5)
        self.assertEqual(vinfo["cited_by_count"], 150)
        self.assertIn("Crossref abstract", vinfo["abstract_snippet"])
        self.assertFalse(vinfo["quality_filtered"])
        self.assertGreater(vinfo["quality_score"], 0)
        self.assertEqual(vinfo["search_sources"], ["openalex", "crossref"])

        self.assertEqual(hallucinated["doi"], "10.9999/fake.2024.001")
        self.assertEqual(hallucinated["confirmation_status"], "review")
        self.assertEqual(hallucinated["tier"], "C")
        self.assertEqual(hallucinated["decided_by"], "")
        hinfo = hallucinated["search_info"]
        self.assertEqual(hinfo["verified_by"], "unverified")
        self.assertTrue(hinfo["quality_filtered"])
        self.assertEqual(hinfo["quality_filter_reason"], engine.AI_REJECT_REASON)
        self.assertEqual(hinfo["quality_score"], 0)
        self.assertEqual(hinfo["stance"], "support")
        self.assertEqual(hinfo["ai_reason"], "声称支持但不存在")

        self.assertEqual(retracted["confirmation_status"], "review")
        self.assertEqual(retracted["tier"], "C")
        rinfo = retracted["search_info"]
        self.assertTrue(rinfo["is_retracted"])
        self.assertTrue(rinfo["quality_filtered"])
        self.assertEqual(rinfo["quality_filter_reason"], engine.AI_RETRACTED_REASON)
        self.assertEqual(rinfo["quality_score"], 0)
        self.assertEqual(rinfo["stance"], "oppose")
        self.assertTrue(rinfo["verified_by"].startswith("openalex"))

        sid = result["session_id"]
        self.assertEqual(self.store.query_rows(sid, stance="oppose")["total"], 1)
        self.assertEqual(self.store.query_rows(sid, quality_filter="passed")["total"], 1)
        self.assertEqual(self.store.query_rows(sid, quality_filter="filtered")["total"], 2)

        self.assertEqual(len(events), 3)
        self.assertEqual([event["done"] for event in events], [1, 2, 3])
        self.assertTrue(all(event["phase"] == "verify" for event in events))
        self.assertEqual(sum(1 for event in events if event["verified"]), 2)
        for url in fake.calls:
            self.assertTrue(url.startswith("https://"), url)
            self.assertTrue(urllib.parse.urlsplit(url).hostname in ALLOWED_HOSTS, url)

    def test_ai_low_flag_and_title_only_verification(self):
        routes = [
            ("api.openalex.org/works/doi:10.1000/real", (200, _oa_work(
                "10.1000/real", "Deep learning for clinical diagnosis", cited=90, fwci=3.5,
                venue_if=5.0, h_index=85), "")),
            ("api.crossref.org/works/", (404, None, "HTTPError")),
            ("api.openalex.org/works?", (200, {"results": [_oa_work(
                "10.1000/titlehit", "Neural networks for pathology", year=2020, cited=40,
                fwci=2.0, venue_if=4.0, h_index=50)]}, "")),
            ("api.openalex.org/sources?", (200, {"results": []}, "")),
            ("api.crossref.org/works?", (200, {"message": {"items": []}}, "")),
        ]
        parsed_ai = {"summary": "", "items": [
            {"title": "Deep learning for clinical diagnosis", "doi": "10.1000/real",
             "stance": "support", "ai_reason": "低质但真实存在", "ai_quality_flag": "low"},
            {"title": "Neural networks for pathology", "year": 2020, "authors": ["Alice Zhang"],
             "stance": "支持", "ai_reason": "题名验真"},
            {"title": "Neural networks for pathology", "year": 2005, "authors": ["Alice Zhang"],
             "stance": "support", "ai_reason": "年份对不上"},
        ]}
        params = engine.SearchParams(query="pathology", mode="ai")
        result = engine.verify_ai_search_result(
            parsed_ai, params, store=self.store,
            http_get=FakeHttp(routes), now_year=NOW_YEAR)
        rows = self.store.query_rows(result["session_id"])["rows"]
        self.assertEqual(len(rows), 3)

        low = rows[0]
        self.assertEqual(low["doi"], "10.1000/real")
        self.assertEqual(low["confirmation_status"], "confirmed")
        self.assertTrue(low["search_info"]["quality_filtered"])
        self.assertEqual(low["search_info"]["quality_filter_reason"],
                         engine.AI_LOW_QUALITY_REASON)
        self.assertGreater(low["search_info"]["quality_score"], 0)
        self.assertEqual(low["search_info"]["stance"], "support")

        title_hit = rows[1]
        self.assertEqual(title_hit["doi"], "10.1000/titlehit")
        self.assertEqual(title_hit["confirmation_status"], "confirmed")
        self.assertEqual(title_hit["tier"], "DIRECT")
        self.assertEqual(title_hit["search_info"]["stance"], "support")
        self.assertEqual(title_hit["search_info"]["ai_reason"], "题名验真")
        self.assertEqual(title_hit["search_info"]["verified_by"], "openalex")

        mismatch = rows[2]
        self.assertEqual(mismatch["confirmation_status"], "review")
        self.assertEqual(mismatch["search_info"]["verified_by"], "unverified")
        self.assertTrue(mismatch["search_info"]["quality_filtered"])
        self.assertEqual(mismatch["search_info"]["quality_filter_reason"],
                         engine.AI_REJECT_REASON)
        self.assertEqual(mismatch["search_info"]["quality_score"], 0)

    def test_verify_candidate_online_guards_doi_title_mismatch(self):
        fake = FakeHttp([
            ("api.openalex.org/works/doi:10.1000/wrong", (200, _oa_work(
                "10.1000/wrong", "A Totally Different Paper About Rocks", cited=10,
                venue_if=3.0, h_index=20), "")),
            ("api.openalex.org/works/doi:", (404, None, "HTTPError")),
            ("api.crossref.org/works/", (404, None, "HTTPError")),
            ("api.openalex.org/works?", (200, {"results": []}, "")),
            ("api.crossref.org/works?", (200, {"message": {"items": []}}, "")),
        ])
        result = sources.verify_candidate_online(
            "Deep learning for clinical diagnosis", doi="10.1000/wrong", year=2021,
            authors=["Alice Zhang"], http_get=fake)
        self.assertFalse(result["verified"])
        self.assertEqual(result["sources"], [])
        self.assertIsNone(result["record"])
        self.assertFalse(result["retracted"])

        good_fake = FakeHttp([
            ("api.openalex.org/works/doi:10.1000/good", (200, _oa_work(
                "10.1000/good", "Deep learning for clinical diagnosis", cited=20,
                venue_if=4.0, h_index=30), "")),
            ("api.crossref.org/works/10.1000/good", (200, {"message": _crossref_item(
                "10.1000/good", "Deep learning for clinical diagnosis", cited=25)}, "")),
            ("api.openalex.org/sources?", (200, {"results": []}, "")),
        ])
        good = sources.verify_candidate_online(
            "Deep learning for clinical diagnosis", doi="https://doi.org/10.1000/GOOD",
            year=2021, http_get=good_fake)
        self.assertTrue(good["verified"])
        self.assertEqual(good["source"], "openalex+crossref")
        self.assertEqual(good["sources"], ["openalex", "crossref"])
        self.assertEqual(good["record"]["doi"], "10.1000/good")
        self.assertEqual(good["record"]["cited_by_count"], 25)
        self.assertGreater(good["match_score"], 0.9)
        self.assertFalse(good["retracted"])


# --------------------------------------------------------------------------- #
# 5. 参数与知网检索式
# --------------------------------------------------------------------------- #
class ParamsAndCnkiTests(unittest.TestCase):
    def test_search_params_defaults_and_normalization(self):
        params = engine.SearchParams(query="  deep   learning ")
        self.assertEqual(params.query, "deep learning")
        self.assertEqual(params.mode, "quick")
        self.assertEqual(params.work_types, "research_review")
        self.assertEqual(params.language, "bilingual")
        self.assertEqual(params.quality_tier, "standard")
        self.assertEqual(params.target_count, 40)
        self.assertEqual(params.sources, list(sources.SOURCE_NAMES))
        self.assertIsNone(params.year_from)
        self.assertIsNone(params.year_to)

        custom = engine.SearchParams(query="ai", mode="AI", year_from="2020", year_to=2024,
                                     language="中文", quality_tier="STRICT",
                                     target_count=500, sources="oa, S2; epmc, pub_scholar, bogus")
        self.assertEqual(custom.mode, "ai")
        self.assertEqual(custom.year_from, 2020)
        self.assertEqual(custom.year_to, 2024)
        self.assertEqual(custom.language, "zh")
        self.assertEqual(custom.quality_tier, "strict")
        self.assertEqual(custom.target_count, 200)
        self.assertEqual(custom.sources,
                         ["openalex", "semantic_scholar", "europepmc", "pubscholar"])
        self.assertEqual(engine.SearchParams(query="ai", language="EN").language, "en")
        self.assertEqual(engine.SearchParams(query="ai", language="whatever").language,
                         "bilingual")
        self.assertEqual(engine.SearchParams(query="ai", quality_tier="bogus").quality_tier,
                         "standard")
        self.assertEqual(engine.SearchParams(query="ai", target_count="abc").target_count, 40)
        self.assertEqual(engine.SearchParams(query="ai", target_count=0).target_count, 1)
        self.assertEqual(engine.SearchParams(query="ai", sources="bogus only").sources,
                         list(sources.SOURCE_NAMES))
        self.assertIsInstance(engine.ensure_params({"query": "ai"}), engine.SearchParams)
        self.assertEqual(engine.ensure_params(custom), custom)

    def test_search_params_validation_errors(self):
        for bad in ({"query": ""}, {"query": "   "},
                    {"query": "ai", "mode": "magic"},
                    {"query": "ai", "year_from": 2024, "year_to": 2020},
                    {"query": "ai", "year_from": "abc"},
                    {"query": "ai", "year_to": 999},
                    {"query": "ai", "year_from": True}):
            with self.assertRaises(ValueError, msg=str(bad)):
                engine.SearchParams(**bad)
        with self.assertRaises(TypeError):
            engine.ensure_params(42)

    def test_build_cnki_query_combinations(self):
        self.assertEqual(engine.build_cnki_query(""), "")
        self.assertEqual(engine.build_cnki_query("   "), "")
        self.assertEqual(engine.build_cnki_query("人工智能"), "SU%='人工智能'")
        self.assertEqual(
            engine.build_cnki_query("深度学习", author="张三", journal="计算机学报",
                                    year_from=2019, year_to=2023),
            "SU%='深度学习' AND AU='张三' AND JN='计算机学报' AND YE BETWEEN ('2019','2023')")
        self.assertEqual(engine.build_cnki_query("AI", year_from=2020, year_to=2020),
                         "SU%='AI' AND YE=2020")
        self.assertEqual(engine.build_cnki_query("AI", year_from=2020), "SU%='AI' AND YE>='2020'")
        self.assertEqual(engine.build_cnki_query("AI", year_to=2020), "SU%='AI' AND YE<='2020'")
        self.assertEqual(engine.build_cnki_query("AI", year_from=2023, year_to=2020),
                         "SU%='AI' AND YE BETWEEN ('2020','2023')")
        self.assertEqual(engine.build_cnki_query("O'Brien  AI"), "SU%='O Brien AI'")
        self.assertEqual(engine.build_cnki_query("主题", author="  作者名  "),
                         "SU%='主题' AND AU='作者名'")


# --------------------------------------------------------------------------- #
# 6. 老库兼容与红线
# --------------------------------------------------------------------------- #
class StoreCompatibilityTests(_StoreCase):
    def test_legacy_rows_without_search_info_remain_compatible(self):
        sid = self.store.create_session([("refs.txt", "refs.txt")], input_kind="batch")
        self.store.record_file_result(
            sid, 1, display_name="refs.txt",
            records=[{"title": "Old paper", "doi": "10.1000/old",
                      "confirmation_status": "confirmed", "tier": "DIRECT"}])
        session = self.store.finalize_session(sid)
        self.assertIsNone(session["search_meta"])
        self.assertEqual(session["options"], {})
        rows = self.store.query_rows(sid)["rows"]
        self.assertEqual(len(rows), 1)
        self.assertNotIn("search_info", rows[0])
        self.assertEqual(self.store.query_rows(sid, quality_filter="passed")["total"], 1)
        self.assertEqual(self.store.query_rows(sid, quality_filter="filtered")["total"], 0)
        self.assertEqual(self.store.query_rows(sid, stance="seminal")["total"], 0)
        self.assertEqual(self.store.query_rows(sid, quality_filter="all")["total"], 1)

    def test_no_ddl_change_for_search_info(self):
        self.store.create_session([], input_kind="search", source_name="文献检索：x",
                                  resumable=False)
        conn = sqlite3.connect(str(self.store.path))
        try:
            columns = [row[1] for row in conn.execute("PRAGMA table_info(discovery_rows)")]
        finally:
            conn.close()
        self.assertNotIn("search_info", columns)
        self.assertIn("record_json", columns)

    def test_module_line_caps_and_red_lines(self):
        root = REPO / "src" / "litman" / "discovery"
        caps = {"search_sources.py": 550, "search_quality.py": 350, "search_engine.py": 500}
        for name, limit in caps.items():
            text = (root / name).read_text(encoding="utf-8")
            self.assertLessEqual(len(text.splitlines()), limit, name)
            lowered = text.casefold()
            self.assertNotIn("scihub", lowered, name)
            self.assertNotIn("shadow", lowered, name)
            self.assertIsNone(__import__("re").search(r"[A-Za-z]:\\", text), name)
        # 环境变量只经 env_lookup 统一入口读取，不直接 os.environ 散读
        self.assertNotIn("os.environ", (root / "search_sources.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
