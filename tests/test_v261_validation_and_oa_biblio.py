"""V2.6.1-T1：文本采样去末页 / arXiv 侧栏编号 / 封面页滑窗 / OA 书目索引 / 截断回池。

五组覆盖：

1. ``validation.pdf_tech``：``text_sample`` 只取完整首页 + 第 2 页前部，
   绝不拼接末页参考文献区（末页 DOI 会造成下游 ``CONFLICT`` 误杀）；
2. ``validation.identity``：arXiv 侧栏 ``arXiv:<id>`` / ``arxiv.org/abs/<id>``
   命中即 ``MATCHED_BY_DOI``；他人编号不得冒充；
3. ``validation.identity``：封面页把正标题推到第 41 行之后、或推到 1500 字符
   之后（逐词换行）时，放宽后的行窗 / 词窗仍能匹配；
4. ``discovery.DOFE_v6``：Crossref ``venue`` HTML 反转义、OpenAlex ``biblio``
   卷期页回填、``openalex_bibliographic_locator`` 的字段级 filter 与首选顺序；
5. ``keepalive``：``max_bytes`` 截断的响应不得还池（否则残余字节错位）。

全部离线：HTTP 只连测试自己起的 ``127.0.0.1`` 服务；PDF 用假后端，不碰磁盘真文件。
"""

import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman.discovery import DOFE_v6 as dofe  # noqa: E402
from litman.keepalive import KeepAlivePool  # noqa: E402
from litman.validation import identity  # noqa: E402
from litman.validation import pdf_tech  # noqa: E402


# --------------------------------------------------------------------------- #
# 1. pdf_tech：文本采样
# --------------------------------------------------------------------------- #
class _Pixmap:
    width = 64
    height = 64
    samples = b"\x10" * (64 * 64)          # 有墨迹，避免被判空白页


class _FakeDoc:
    def __init__(self, pages):
        self.pages = pages

    def close(self):
        pass


class _FakeBackend:
    """只实现 ``validate_pdf_technical`` 用到的协议，不依赖 PyMuPDF。"""

    name = "fake"

    def __init__(self, pages):
        self.pages = pages

    def open(self, _path):
        return _FakeDoc(self.pages)

    def needs_password(self, _doc):
        return False

    def authenticate(self, _doc, _password):
        return True

    def page_count(self, _doc):
        return len(self.pages)

    def render(self, _doc, _index, _scale):
        return _Pixmap()

    def page_text(self, _doc, index):
        return self.pages[index]

    def has_images(self, _doc, _index):
        return False

    def metadata(self, _doc):
        return {"title": "Sampling test"}

    def close(self, _doc):
        pass


def _run_tech(pages):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sample.pdf"
        path.write_bytes(b"%PDF-1.7\n% fake payload\n")
        return pdf_tech.validate_pdf_technical(path, backend=_FakeBackend(pages))


class TextSampleTests(unittest.TestCase):
    def test_last_page_reference_doi_never_leaks_into_sample(self):
        """末页参考文献区的 DOI 一旦进 sample，下游 identity 会判成 CONFLICT。"""
        first = "Atmospheric deposition of microplastics in remote mountain lakes\n" + "x" * 2000
        second = "2\nMethods\nWe sampled twelve lakes during the summer of 2019.\n" + "y" * 1200
        last = "References\n1. Smith J. (2018) Environ. Pollut. 10.1016/j.envpol.2018.01.001\n"
        result = _run_tech([first, second, last])
        self.assertEqual(result.page_count, 3)
        self.assertNotIn("10.1016/j.envpol.2018.01.001", result.text_sample)
        self.assertNotIn("References", result.text_sample)

    def test_sample_keeps_full_first_page_and_second_page_head(self):
        first = "A" * 3400 + "TAIL-OF-PAGE-ONE"
        second = "SECOND-PAGE-HEAD-" + "b" * 3000 + "SECOND-PAGE-TAIL"
        result = _run_tech([first, second, "References\nnothing here\n"])
        # 首页取 3500 字符：3400 个 A 全覆盖，"TAIL-OF-PAGE-ONE" 在第 3400 位之后仍被纳入
        self.assertIn("A" * 3400, result.text_sample)
        self.assertIn("SECOND-PAGE-HEAD-", result.text_sample)
        self.assertNotIn("SECOND-PAGE-TAIL", result.text_sample, "第 2 页只取前 1500 字符")
        self.assertLessEqual(len(result.text_sample), 5000)

    def test_single_page_sample_is_first_page_only(self):
        result = _run_tech(["only page " + "z" * 100])
        self.assertIn("only page", result.text_sample)
        self.assertLessEqual(len(result.text_sample), 3500)


# --------------------------------------------------------------------------- #
# 2/3. identity：arXiv 侧栏编号 + 封面页滑窗
# --------------------------------------------------------------------------- #
TITLE = "Winners and losers in a long-term study of atmospheric pollution"


def _target(**kwargs):
    payload = dict(title=TITLE, first_author_family="Doe", year=2021, kind="ARTICLE")
    payload.update(kwargs)
    return identity.WorkTarget(**payload)


class ArxivSidebarTests(unittest.TestCase):
    def test_sidebar_id_matches_arxiv_doi(self):
        text = ("arXiv:2103.12345v2 [cs.CL] 15 Mar 2021\n" + TITLE + "\nJane Doe, John Smith\n2021")
        result = identity.classify_identity(
            {}, text, _target(doi="10.48550/arxiv.2103.12345"), page_count=12)
        self.assertEqual(result.method, "MATCHED_BY_DOI")
        self.assertEqual(result.evidence["reason"], "arxiv_sidebar_match")
        self.assertIn("arXiv:2103.12345", result.evidence["extracted"]["arxiv_sidebar"])

    def test_abs_url_matches_arxiv_doi(self):
        text = ("Submitted to https://arxiv.org/abs/2103.12345\n" + TITLE + "\nJane Doe\n2021")
        result = identity.classify_identity(
            {}, text, _target(doi="10.48550/arXiv.2103.12345v3"), page_count=9)
        self.assertEqual(result.method, "MATCHED_BY_DOI")

    def test_other_arxiv_id_does_not_impersonate(self):
        """正文提到别人的预印本编号时不能算命中本目标。"""
        text = ("As shown in arXiv:2401.99999 we follow the same protocol.\n"
                + TITLE + "\nJane Doe\n2021")
        result = identity.classify_identity(
            {}, text, _target(doi="10.48550/arxiv.2103.12345"), page_count=9)
        self.assertNotEqual(result.method, "MATCHED_BY_DOI")
        self.assertIsNone(result.evidence["extracted"]["arxiv_sidebar"])

    def test_arxiv_sidebar_suppresses_doi_conflict(self):
        """首页同时印着版后正式 DOI 与侧栏编号：是同一篇，不许判冲突。"""
        text = ("arXiv:2103.12345v2 [cs.CL]\n\u00a9 2021 Elsevier 10.1016/j.atmosenv.2021.01.001\n"
                + TITLE + "\nJane Doe\n2021")
        result = identity.classify_identity(
            {}, text, _target(doi="10.48550/arxiv.2103.12345"), page_count=11)
        self.assertEqual(result.method, "MATCHED_BY_DOI")

    def test_non_arxiv_target_still_conflicts(self):
        """非 arXiv 目标不受侧栏逻辑影响：旧语义（doi_conflict）必须保留。"""
        text = ("arXiv:2103.12345v2 [cs.CL]\n10.1016/j.atmosenv.2021.01.001\n" + TITLE + "\nJane Doe\n2021")
        result = identity.classify_identity(
            {}, text, _target(doi="10.5555/elsevier.2021.001"), page_count=11)
        self.assertEqual(result.method, "CONFLICT")
        self.assertEqual(result.evidence["reason"], "doi_conflict")
        self.assertIsNone(result.evidence["extracted"]["arxiv_sidebar"])


class CoverPageWindowTests(unittest.TestCase):
    def test_title_beyond_forty_lines_still_matches(self):
        """HAL / SSRN 封面页把正标题挤到 40 行之后：行窗必须放宽到 80 行。"""
        cover = ["HAL Id: hal-01234567", "https://hal.archives-ouvertes.fr/hal-01234567",
                 "Submitted on 15 Mar 2021", "HAL is a multi-disciplinary open access archive"]
        # 45 行样例行，每行 60 字符 ≈ 2700 字符：既越过 40 行，也越过旧的 1500 字符词窗
        filler = ["Licence boilerplate clause %02d %s" % (i, "q" * 32) for i in range(45)]
        head = "\n".join(cover + filler)
        body = "\n".join(["Winners and losers in a long-term",
                          "study of atmospheric pollution",
                          "Jane Doe, John Smith", "2021"])
        result = identity.classify_identity({}, head + "\n" + body, _target(), page_count=20)
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")
        self.assertGreaterEqual(result.evidence["fields"]["title_similarity"], 0.85)

    def test_word_per_line_title_beyond_1500_chars_still_matches(self):
        """逐词换行排版 + 封面页：旧的 1500 字符 / 220 词窗口够不到，放宽后必须命中。"""
        cover = ["HAL Id: hal-01234567", "Submitted on 15 Mar 2021"]
        filler = ["Licence boilerplate clause %02d %s" % (i, "q" * 34) for i in range(40)]
        head = "\n".join(cover + filler)          # ≈2400 字符，远超旧 1500 字符词窗
        body = "\n".join(list(TITLE.split()) + ["Jane Doe, John Smith", "2021"])
        result = identity.classify_identity({}, head + "\n" + body, _target(), page_count=20)
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")
        self.assertGreaterEqual(result.evidence["fields"]["title_similarity"], 0.85)


# --------------------------------------------------------------------------- #
# 4. DOFE_v6：Crossref venue 反转义 / OpenAlex biblio / 书目定位首选
# --------------------------------------------------------------------------- #
class CrossrefVenueTests(unittest.TestCase):
    def test_html_entities_are_unescaped_in_venue(self):
        item = {"DOI": "10.1002/eco.1234",
                "title": ["A study of <i>Carex</i> in fens"],
                "container-title": ["Journal of&nbsp;Ecology &amp; Biogeography"],
                "short-container-title": ["J. Ecol. &amp; Biogeogr."],
                "author": [{"given": "Jane", "family": "Doe"}],
                "issued": {"date-parts": [[2019, 4]]}}
        candidate = dofe.crossref_to_candidate(item)
        self.assertEqual(candidate["venue"], "Journal of Ecology & Biogeography")
        self.assertEqual(candidate["short_venue"], "J. Ecol. & Biogeogr.")
        self.assertNotIn("&amp;", candidate["venue"])
        self.assertNotIn("<i>", candidate["title"])

    def test_escaped_venue_still_matches_reference_journal(self):
        item = {"DOI": "10.1002/eco.1234", "container-title": ["Journal of&nbsp;Ecology"],
                "short-container-title": [], "issued": {"date-parts": [[2019]]}}
        candidate = dofe.crossref_to_candidate(item)
        self.assertTrue(dofe.journal_matches("J. Ecol.", candidate))


class OpenAlexBiblioTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.client = dofe.ApiClient("", 0.0, 5.0, Path(self._tmp.name) / "cache.json")
        self.addCleanup(self.client._keepalive.close)

    def _item(self, **biblio):
        return {"doi": "https://doi.org/10.1016/j.atmosenv.1999.01.001",
                "title": "Trace metals in mosses",
                "publication_year": 1999,
                "type": "article",
                "authorships": [{"author": {"display_name": "Jane Doe"}}],
                "primary_location": {"source": {"display_name": "Atmospheric Environment"}},
                "biblio": biblio}

    def test_volume_issue_pages_come_from_biblio(self):
        candidate = dofe.openalex_to_candidate(
            self._item(volume="38", issue="4", first_page="345", last_page="352"))
        self.assertEqual(candidate["volume"], "38")
        self.assertEqual(candidate["issue"], "4")
        self.assertEqual(candidate["page"], "345-352")

    def test_single_page_is_not_turned_into_a_range(self):
        candidate = dofe.openalex_to_candidate(self._item(volume="7", first_page="e12345"))
        self.assertEqual(candidate["volume"], "7")
        self.assertEqual(candidate["page"], "e12345")

    def test_missing_biblio_degrades_to_empty_fields(self):
        item = self._item()
        item.pop("biblio")
        candidate = dofe.openalex_to_candidate(item)
        self.assertEqual((candidate["volume"], candidate["issue"], candidate["page"]),
                         ("", "", ""))

    def test_locator_builds_field_level_filter(self):
        captured = {}

        def fake_get(url, params, **_kwargs):
            captured.update({"url": url, "params": params})
            return {"results": [self._item(volume="38", first_page="345", last_page="352")]}

        self.client.get = fake_get
        ref = dofe.Reference(number="1", raw="G. Hodgson, Atmos. Environ. 38, 345 (1999).",
                             title="", author="G. Hodgson", year=1999,
                             embedded_dois=[], journal="Atmos. Environ.", volume="38",
                             pages="345-352")
        found = self.client.openalex_bibliographic_locator(ref)
        self.assertEqual(captured["url"], "https://api.openalex.org/works")
        self.assertEqual(captured["params"]["filter"],
                         "biblio.volume:38,biblio.first_page:345,"
                         "publication_year:1998|1999|2000")
        self.assertIn("biblio", captured["params"]["select"])
        self.assertEqual(captured["params"]["per-page"], 25)
        self.assertEqual(found[0]["volume"], "38")

    def test_locator_skips_incomplete_coordinates(self):
        self.client.get = mock.Mock(side_effect=AssertionError("不该发请求"))
        ref = dofe.Reference(number="1", raw="...", title="", author="G. Hodgson", year=1999,
                             embedded_dois=[], journal="Atmos. Environ.", volume="38", pages="")
        self.assertEqual(self.client.openalex_bibliographic_locator(ref), [])

    def test_headline_search_also_requests_biblio(self):
        captured = {}

        def fake_get(url, params, **_kwargs):
            captured.update(params)
            return {"results": []}

        self.client.get = fake_get
        ref = dofe.Reference(number="1", raw="...", title="Trace metals in mosses",
                             author="J. Doe", year=1999, embedded_dois=[], journal="",
                             volume="", pages="")
        self.client.openalex_search(ref)
        self.assertIn("biblio", captured["select"])


class BibliographicSourceOrderTests(unittest.TestCase):
    def _ref(self):
        return dofe.Reference(number="1", raw="G. Hodgson, Atmos. Environ. 38, 345 (1999).",
                              title="", author="G. Hodgson", year=1999, embedded_dois=[],
                              journal="Atmos. Environ.", volume="38", pages="345-352")

    def test_openalex_locator_runs_first_and_short_circuits(self):
        calls = []

        def make(label, payload):
            def _fetch(_ref):
                calls.append(label)
                return payload
            return _fetch

        confirmed = {"doi": "10.1016/j.atmosenv.1999.01.001", "title": "Trace metals in mosses",
                     "year": 1999, "years": [1999], "authors": ["G. Hodgson"],
                     "source": "OpenAlex", "kind": "journal-article",
                     "venue": "Atmospheric Environment", "volume": "38", "page": "345-352",
                     "short_venue": ""}
        client = mock.Mock()
        client.openalex_bibliographic_locator = make("openalex", [confirmed])
        client.crossref_bibliographic_locator = make("crossref", [])
        client.europepmc_bibliographic_locator = make("europepmc", [])
        result = dofe._resolve_bibliographic(self._ref(), client)
        self.assertEqual(calls, ["openalex"], "OpenAlex 命中后不应再打其他源")
        self.assertEqual(result.status, "已确认")
        self.assertEqual(result.doi, "10.1016/j.atmosenv.1999.01.001")

    def test_falls_back_when_openalex_finds_nothing(self):
        calls = []

        def make(label, payload):
            def _fetch(_ref):
                calls.append(label)
                return payload
            return _fetch

        client = mock.Mock()
        client.openalex_bibliographic_locator = make("openalex", [])
        client.crossref_bibliographic_locator = make("crossref", [])
        client.europepmc_bibliographic_locator = make("europepmc", [])
        result = dofe._resolve_bibliographic(self._ref(), client)
        self.assertEqual(calls, ["openalex", "crossref", "europepmc"])
        self.assertEqual(result.status, "未找到")


# --------------------------------------------------------------------------- #
# 5. keepalive：max_bytes 截断不得还池
# --------------------------------------------------------------------------- #
class _TruncationHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):                      # noqa: N802 - http.server 约定
        cfg = self.server.cfg
        cfg["ports"].append(self.client_address[1])
        body = (b"A" * 4000) if self.path.startswith("/big") else b"B" * 32
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class KeepAliveTruncationTests(unittest.TestCase):
    def test_truncated_response_is_not_returned_to_the_pool(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _TruncationHandler)
        httpd.cfg = {"ports": []}
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        pool = KeepAlivePool()
        self.addCleanup(pool.close)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = "http://127.0.0.1:%d" % httpd.server_address[1]

        status, _headers, body = pool.request(base + "/big", max_bytes=100)
        self.assertEqual(status, 200)
        self.assertEqual(len(body), 100)

        # 残余 3900 字节还在 socket 里；若这条连接被还池，下一次请求会把正文当响应头读。
        status, _headers, body = pool.request(base + "/small")
        self.assertEqual(status, 200, "截断连接的残余字节会直接破坏下一次响应")
        self.assertEqual(body, b"B" * 32)
        self.assertNotEqual(httpd.cfg["ports"][0], httpd.cfg["ports"][1],
                            "截断后必须换新连接")

    def test_fully_read_response_is_still_pooled(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), _TruncationHandler)
        httpd.cfg = {"ports": []}
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        pool = KeepAlivePool()
        self.addCleanup(pool.close)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = "http://127.0.0.1:%d" % httpd.server_address[1]

        pool.request(base + "/small")
        pool.request(base + "/small")
        self.assertEqual(httpd.cfg["ports"][0], httpd.cfg["ports"][1],
                         "small 响应完整读完，连接应复用")


if __name__ == "__main__":
    unittest.main()
