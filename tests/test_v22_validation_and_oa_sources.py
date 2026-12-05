"""V2.2-T1：修复双重校验误杀 + 合法绿 OA 多源扩容（纯离线）。

所有 HTTP 交互只连测试自己起的 ``127.0.0.1`` 服务；没有任何真实外网请求。
PDF 由 pymupdf 现场合成，随临时目录销毁，不入库。
"""

import json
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

from litman.acquisition import oa_discovery  # noqa: E402
from litman.acquisition import sources as src  # noqa: E402
from litman.acquisition.downloader import DownloadOutcome  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    BhlOAAdapter,
    Candidate,
    CoreOAAdapter,
    EuropePMCSourceAdapter,
    HttpTransport,
    OpenAireOAAdapter,
    OpenAlexSourceAdapter,
    SemanticScholarOAAdapter,
    rank_candidates,
)
from litman.db import Database  # noqa: E402
from litman.discovery import BibRecord, doi_storage  # noqa: E402
from litman.pipeline import execute_bib_records, explain_error_code  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.validation.identity import (  # noqa: E402
    WorkTarget,
    classify_identity,
    extract_dois,
    title_similarity,
)

DOI_ALPHA = "10.1234/alpha"
DOI_CONFLICT = "10.9999/other-work"
TITLE_LONG = ("Structural variation of the human genome across populations "
              "and its functional consequences")


# --------------------------------------------------------------------------- #
# 本地 HTTP 夹具
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音
        pass

    def _serve(self):
        cfg = self.server.cfg
        cfg["requests"].append({"path": self.path, "headers": dict(self.headers)})
        route = None
        for prefix, value in cfg["routes"].items():
            if self.path.startswith(prefix):
                route = value
                break
        if route is None:
            status, content_type, body = 404, "text/plain", b"not found"
        else:
            status, content_type, body = route
            if callable(body):
                body = body(self)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._serve()


class LocalServer:
    def __init__(self, routes=None):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.cfg = {"routes": dict(routes or {}), "requests": []}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    @property
    def requests(self) -> list:
        return self.server.cfg["requests"]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def json_route(payload):
    return 200, "application/json", json.dumps(payload).encode("utf-8")


def header_of(headers, name) -> str:
    for key, value in headers.items():
        if key.casefold() == name.casefold():
            return value
    return ""


def make_pdf(path, lines):
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 18
    doc.save(str(path))
    doc.close()
    return Path(path)


# --------------------------------------------------------------------------- #
# 1. 身份校验：包裹符 / 年容差 / 折行标题 / 数据仓储 DOI
# --------------------------------------------------------------------------- #
class WrappedDoiTests(unittest.TestCase):
    def test_unicode_brackets_do_not_glue_into_the_key(self):
        for wrapped in ("⟨10.1093/bioinformatics/btg412⟩",
                        "《10.1093/bioinformatics/btg412》",
                        "⟪10.1093/bioinformatics/btg412⟫",
                        "【10.1093/bioinformatics/btg412】."):
            self.assertEqual(extract_dois(wrapped), ["10.1093/bioinformatics/btg412"],
                             wrapped)

    def test_hal_cover_page_matches_by_doi(self):
        page = ("⟨10.1093/bioinformatics/btg412⟩\n"
                "Smith J, Doe A\n"
                "Bioinformatics\n"
                "2003\n")
        result = classify_identity({}, page,
                                   WorkTarget(doi="10.1093/bioinformatics/btg412"))
        self.assertEqual(result.method, "MATCHED_BY_DOI", result.evidence)
        self.assertEqual(result.evidence["reason"], "doi_match")


class YearToleranceTests(unittest.TestCase):
    PAGE = "Deep Learning for Testing\nZhang Wei\n2020\nSome body text"

    def test_one_year_earlier_is_accepted_and_recorded(self):
        result = classify_identity({}, self.PAGE,
                                   WorkTarget(title="Deep Learning for Testing",
                                              first_author_family="Zhang", year=2021))
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE", result.evidence)
        fields = result.evidence["fields"]
        self.assertFalse(fields["year_exact"])
        self.assertTrue(fields["year_tolerance_used"])
        self.assertTrue(fields["year_found"])

    def test_one_year_later_is_accepted(self):
        result = classify_identity({}, self.PAGE,
                                   WorkTarget(title="Deep Learning for Testing",
                                              first_author_family="Zhang", year=2019))
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")

    def test_exact_year_does_not_flag_tolerance(self):
        result = classify_identity({}, self.PAGE,
                                   WorkTarget(title="Deep Learning for Testing",
                                              first_author_family="Zhang", year=2020))
        self.assertTrue(result.evidence["fields"]["year_exact"])
        self.assertFalse(result.evidence["fields"]["year_tolerance_used"])

    def test_two_year_gap_is_still_insufficient(self):
        result = classify_identity({}, self.PAGE,
                                   WorkTarget(title="Deep Learning for Testing",
                                              first_author_family="Zhang", year=2022))
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE")
        self.assertFalse(result.evidence["fields"]["year_tolerance_used"])


class WrappedTitleTests(unittest.TestCase):
    PAGE = ("Structural variation of the human genome\n"
            "across populations and its functional\n"
            "consequences\n"
            "Smith J\n"
            "2015\n")

    def test_single_line_alone_would_fail(self):
        self.assertLess(title_similarity(TITLE_LONG,
                                         "Structural variation of the human genome"),
                        0.85)

    def test_two_or_three_line_window_matches(self):
        result = classify_identity({}, self.PAGE,
                                   WorkTarget(title=TITLE_LONG,
                                              first_author_family="Smith", year=2015))
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE", result.evidence)
        self.assertGreaterEqual(result.evidence["fields"]["title_similarity"], 0.85)


class RepositoryDoiTests(unittest.TestCase):
    def _page(self, doi):
        return ("Structural variation of the human genome across\n"
                "populations and its functional consequences\n"
                "Smith J\n2015\ndoi:%s\n" % doi)

    def test_dataset_doi_does_not_veto_a_confident_match(self):
        result = classify_identity(
            {}, self._page("10.7927/h4vd6wct"),
            WorkTarget(doi="10.1093/bioinformatics/btg412", title=TITLE_LONG,
                       first_author_family="Smith", year=2015))
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE", result.evidence)
        self.assertEqual(result.evidence["ignored_repository_dois"], ["10.7927/h4vd6wct"])

    def test_other_doi_still_conflicts(self):
        result = classify_identity(
            {}, self._page(DOI_CONFLICT),
            WorkTarget(doi=DOI_ALPHA, title=TITLE_LONG,
                       first_author_family="Smith", year=2015))
        self.assertEqual(result.method, "CONFLICT")
        self.assertEqual(result.evidence["reason"], "doi_conflict")
        self.assertNotIn("ignored_repository_dois", result.evidence)

    def test_weak_evidence_does_not_rescue_a_repository_doi(self):
        """标题不够长时，仓储 DOI 仍按原文冲突处理——放行门槛不能被稀释。"""
        result = classify_identity(
            {}, "Short title\nSmith J\n2015\ndoi:10.5281/zenodo.123456",
            WorkTarget(doi=DOI_ALPHA, title="Short title",
                       first_author_family="Smith", year=2015))
        self.assertEqual(result.method, "CONFLICT")


# --------------------------------------------------------------------------- #
# 2. 已下载待核实文件不被后续 403 淹没
# --------------------------------------------------------------------------- #
class _DbCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))
        self.config = PortableConfig()
        self.db = Database(self.paths.root)
        self.addCleanup(self._close_db)
        self.db.register_library("lib-a", "A", str(self.lib))

    def _close_db(self):
        try:
            self.db.close()
        except Exception:  # noqa: BLE001
            pass


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class NeedReviewNotDrownedTests(_DbCase):
    class _Chain:
        def __init__(self, candidates):
            self.candidates = candidates

        def collect_candidates(self, doi, *, target="A", batch_id=None, item_id="0"):
            return list(self.candidates), []

    class _Downloader:
        def __init__(self, pdf_path, review_url):
            self.pdf_path = pdf_path
            self.review_url = review_url
            self.calls = []

        def download(self, *, job_id, item_id, library_id, doi, url, source="stub"):
            self.calls.append(url)
            if url == self.review_url:
                return DownloadOutcome(True, "DOWNLOADED", path=str(self.pdf_path),
                                       bytes_written=1, http_status=200)
            return DownloadOutcome(False, "FORBIDDEN", http_status=403, reason="forbidden")

    def test_need_review_survives_a_later_forbidden_mirror(self):
        bad_identity = make_pdf(self.base / "wrong.pdf",
                                ["Title", "doi:%s" % DOI_CONFLICT, "Zhang Wei", "2020"])
        chain = self._Chain([
            Candidate("europepmc", "https://europepmc.example/paper.pdf", doi=DOI_ALPHA,
                      note="pmc_pdf"),
            Candidate("openalex", "https://publisher.example/paper.pdf", doi=DOI_ALPHA,
                      note="oa_pdf"),
        ])
        downloader = self._Downloader(bad_identity, chain.candidates[0].url)
        record = BibRecord(doi=DOI_ALPHA, title="Title", first_author_family="Zhang",
                           year=2020, confirmation_status="confirmed", tier="A")

        result = execute_bib_records(self.db, self.paths, self.config, "lib-a", [record],
                                     source_chain=chain, downloader=downloader,
                                     allow_network=True)

        self.assertEqual(result.counts["review"], 1, result.items)
        self.assertEqual(result.counts["failed"], 0, "403 不得淹没已下载的待核实件")
        item = result.items[0]
        self.assertEqual(item["stage"], "NEED_REVIEW")
        self.assertEqual(item["error_code"], "NEED_REVIEW")
        self.assertIn("CONFLICT", item["detail"], "必须保留身份校验结论")
        self.assertEqual(len(downloader.calls), 2, "两个镜像都要试")
        self.assertEqual(list(self.lib.rglob("*.pdf")), [], "待核实件绝不入库")

    def test_max_mirrors_allows_ten_candidates(self):
        from litman.pipeline import orchestrator
        self.assertEqual(orchestrator.MAX_MIRRORS, 10)


# --------------------------------------------------------------------------- #
# 3. OpenAIRE
# --------------------------------------------------------------------------- #
class OpenAireTests(unittest.TestCase):
    def _adapter(self, server, **kwargs):
        return OpenAireOAAdapter(HttpTransport(timeout=5),
                                 base_url=server.base + "/graph/v2", **kwargs)

    def test_extracts_institutional_pdf_and_rejects_html(self):
        payload = {"results": [{
            "pid": DOI_ALPHA,
            "instances": [{
                "accessRight": {"code": "OPEN"},
                "urls": [
                    "https://eprints.example.ac.uk/123/1/paper.pdf",
                    "https://doi.org/%s" % DOI_ALPHA,
                    "https://pubmed.ncbi.nlm.nih.gov/12345678/",
                    "https://www.semanticscholar.org/paper/abc",
                    "https://repo.example.org/bitstream/handle/9/paper",
                ],
            }],
        }]}
        with LocalServer({"/graph/v2/researchProducts": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
            path = server.requests[0]["path"]
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        urls = [candidate.url for candidate in result.candidates]
        self.assertIn("https://eprints.example.ac.uk/123/1/paper.pdf", urls)
        self.assertIn("https://repo.example.org/bitstream/handle/9/paper", urls)
        self.assertFalse(any("doi.org" in url for url in urls), "跳转页不是 PDF")
        self.assertFalse(any("pubmed" in url for url in urls))
        self.assertFalse(any("semanticscholar" in url for url in urls))
        self.assertIn("pid=", path)
        self.assertIn("10.1234%2Falpha", path)

    def test_doi_mismatch_is_rejected(self):
        payload = {"results": [{"pid": DOI_CONFLICT,
                                "instances": [{"urls": ["https://x.org/a.pdf"]}]}]}
        with LocalServer({"/graph/v2/researchProducts": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "DOI_MISMATCH")
        self.assertEqual(result.candidates, [])

    def test_closed_instance_yields_no_candidate(self):
        payload = {"results": [{"pid": DOI_ALPHA, "instances": [
            {"accessRight": {"code": "CLOSED"}, "urls": ["https://x.org/a.pdf"]}]}]}
        with LocalServer({"/graph/v2/researchProducts": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "NO_OA_CANDIDATE")
        self.assertEqual(result.candidates, [])

    def test_coar_open_access_code_is_accepted(self):
        """真实 Graph v2 形态：`{"code": "c_abf2", "label": "OPEN"}`（以及只有 code 时）。

        这是线上级回归：只认 label 的旧实现会把 100% 的开放链接静默跳过。
        """
        payload = {"results": [
            {   # 带 URL 前缀的 pid：也必须清洗后精确匹配，不能误判 DOI_MISMATCH
                "pid": "https://doi.org/" + DOI_ALPHA,
                "instances": [{
                    "accessRight": {"code": "c_abf2", "label": "OPEN"},
                    "urls": ["https://eprints.gla.ac.uk/123/1/paper.pdf"],
                }],
            },
            {   # 只有 code、没有 label 的记录同样必须放行
                "pids": [{"scheme": "doi", "value": "doi:" + DOI_ALPHA}],
                "instances": [{
                    "accessRight": {"code": "c_abf2"},
                    "urls": ["https://eprints.gla.ac.uk/456/1/other.pdf"],
                }],
            },
        ]}
        with LocalServer({"/graph/v2/researchProducts": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        urls = [candidate.url for candidate in result.candidates]
        self.assertIn("https://eprints.gla.ac.uk/123/1/paper.pdf", urls)
        self.assertIn("https://eprints.gla.ac.uk/456/1/other.pdf", urls)

    def test_coar_closed_code_is_skipped(self):
        """明确闭源/受限（c_14cb / CLOSED）必须跳过，不产出候选。"""
        payload = {"results": [{"pid": DOI_ALPHA, "instances": [{
            "accessRight": {"code": "c_14cb", "label": "CLOSED"},
            "urls": ["https://eprints.gla.ac.uk/789/1/closed.pdf"],
        }]}]}
        with LocalServer({"/graph/v2/researchProducts": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "NO_OA_CANDIDATE")
        self.assertEqual(result.candidates, [])


# --------------------------------------------------------------------------- #
# 4. CORE / BHL：无 Key 禁用，有 Key 只走头/约定参数
# --------------------------------------------------------------------------- #
class CoreTests(unittest.TestCase):
    KEY = "CORE-SECRET-KEY"

    def test_disabled_without_key_and_never_fakes_one(self):
        adapter = CoreOAAdapter(HttpTransport(timeout=5), base_url="http://127.0.0.1:1/v3",
                                api_key="")
        self.assertFalse(adapter.enabled)
        result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "SKIPPED_NO_KEY")
        self.assertTrue(result.skipped)
        self.assertEqual(result.candidates, [])

    def test_key_goes_in_header_only(self):
        payload = {"results": [{
            "doi": DOI_ALPHA,
            "downloadUrl": "https://core.ac.uk/download/pdf/999.pdf",
            "sourceFulltextUrls": ["https://eprints.example.ac.uk/123/1/paper.pdf"],
        }]}
        with LocalServer({"/v3/search/works": json_route(payload)}) as server:
            adapter = CoreOAAdapter(HttpTransport(timeout=5), base_url=server.base + "/v3",
                                    api_key=self.KEY)
            self.assertTrue(adapter.enabled)
            result = adapter.fetch(doi=DOI_ALPHA)
            sent = server.requests[0]
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertEqual(header_of(sent["headers"], "Authorization"), "Bearer " + self.KEY)
        self.assertNotIn(self.KEY, sent["path"])
        urls = [candidate.url for candidate in result.candidates]
        self.assertEqual(urls[0], "https://eprints.example.ac.uk/123/1/paper.pdf",
                         "机构库直链要排在 core.ac.uk 自己的下载口之前")
        self.assertIn("https://core.ac.uk/download/pdf/999.pdf", urls)
        blob = json.dumps([c.as_safe_dict() for c in result.candidates])
        self.assertNotIn(self.KEY, blob)

    def test_rate_limited_is_reported_as_such(self):
        with LocalServer({"/v3/search/works": (429, "application/json", b"{}")}) as server:
            adapter = CoreOAAdapter(HttpTransport(timeout=5), base_url=server.base + "/v3",
                                    api_key=self.KEY)
            result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "RATE_LIMITED")


class BhlTests(unittest.TestCase):
    KEY = "BHL-SECRET-KEY"

    def test_disabled_without_key(self):
        adapter = BhlOAAdapter(HttpTransport(timeout=5), base_url="http://127.0.0.1:1/api3",
                               api_key="")
        self.assertFalse(adapter.enabled)
        result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "SKIPPED_NO_KEY")
        self.assertTrue(result.skipped)

    def test_key_uses_api_param_and_is_stripped_from_candidates(self):
        payload = {"Status": "ok", "Result": {
            "PdfUrl": "https://ia.example.org/scan.pdf?apikey=%s" % self.KEY,
            "ItemUrl": "https://www.biodiversitylibrary.org/item/1",
        }}
        with LocalServer({"/api3": json_route(payload)}) as server:
            adapter = BhlOAAdapter(HttpTransport(timeout=5), base_url=server.base + "/api3",
                                   api_key=self.KEY)
            result = adapter.fetch(doi=DOI_ALPHA)
            path = server.requests[0]["path"]
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertIn("apikey=", path, "BHL 的接口约定要求 key 走查询参数")
        candidate_urls = [candidate.url for candidate in result.candidates]
        self.assertEqual(candidate_urls, ["https://ia.example.org/scan.pdf"],
                         "候选中必须剥离 apikey 且只收 PDF")
        self.assertNotIn(self.KEY, json.dumps([c.as_safe_dict() for c in result.candidates]))

    def test_non_pdf_payload_yields_no_candidate(self):
        payload = {"Status": "ok", "Result": {"ItemUrl": "https://bhl.org/item/1"}}
        with LocalServer({"/api3": json_route(payload)}) as server:
            adapter = BhlOAAdapter(HttpTransport(timeout=5), base_url=server.base + "/api3",
                                   api_key=self.KEY)
            result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "NO_OA_CANDIDATE")
        self.assertEqual(result.candidates, [])


# --------------------------------------------------------------------------- #
# 5. OpenAlex 可选 Key 只走 Authorization
# --------------------------------------------------------------------------- #
class OpenAlexKeyTests(unittest.TestCase):
    KEY = "OPENALEX-SECRET-KEY"

    def _body(self):
        return json.dumps({
            "id": "https://openalex.org/W123",
            "doi": "https://doi.org/" + DOI_ALPHA,
            "display_name": "A synthetic work",
            "publication_year": 2015,
            "best_oa_location": None,
            "locations": [{
                "is_oa": True, "landing_page_url": "https://example.org/landing",
                "pdf_url": "https://example.org/paper.pdf", "id": "L1",
                "source": {"id": "https://openalex.org/S1", "display_name": "J",
                           "type": "journal"},
            }],
        }).encode("utf-8")

    def test_key_is_sent_as_bearer_header_only(self):
        seen = {}

        class _Transport(HttpTransport):
            mode = "OFFLINE_STUB"

            def get(self, origin, path, request, cancelled, *, headers=None):
                seen["path"] = path
                seen["headers"] = dict(headers or {})
                return oa_discovery.Response(origin, path, 200,
                                             {"Content-Type": "application/json"},
                                             self_body, 1)

        self_body = self._body()
        adapter = OpenAlexSourceAdapter(_Transport(), api_key=self.KEY)
        result = adapter.fetch(doi=DOI_ALPHA, target="A", batch_id="a" * 64, item_id="i1")
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertEqual(header_of(seen["headers"], "Authorization"), "Bearer " + self.KEY)
        self.assertNotIn(self.KEY, seen["path"])
        self.assertNotIn(self.KEY,
                         json.dumps([c.as_safe_dict() for c in result.candidates]))

    def test_no_key_means_no_authorization_header(self):
        seen = {}

        class _Transport(HttpTransport):
            mode = "OFFLINE_STUB"

            def get(self, origin, path, request, cancelled, *, headers=None):
                seen["headers"] = dict(headers or {})
                return oa_discovery.Response(origin, path, 200, {}, self_body, 1)

        self_body = self._body()
        adapter = OpenAlexSourceAdapter(_Transport(), api_key="")
        adapter.fetch(doi=DOI_ALPHA, target="A", batch_id="a" * 64, item_id="i1")
        self.assertEqual(seen["headers"], {})


# --------------------------------------------------------------------------- #
# 6. PMC 双直链 / BMC 归一化 / 排序
# --------------------------------------------------------------------------- #
class PmcAndBmcTests(unittest.TestCase):
    def test_europepmc_prefers_the_anonymous_aws_bucket_then_the_renderer(self):
        # 实测：ptpmcrender 批量请求经常 403，先走 AWS Registry of Open Data 的
        # 匿名公开桶；pmc_backup_pdf_url 仍是已知 100% 反爬等待页，不再自动塞入。
        payload = {"resultList": {"result": [{
            "id": "3845118", "pmcid": "PMC3845118", "doi": DOI_ALPHA,
            "fullTextUrlList": {"fullTextUrl": []},
        }]}}
        with LocalServer({"/rest/search": json_route(payload)}) as server:
            adapter = EuropePMCSourceAdapter(HttpTransport(timeout=5),
                                             base_url=server.base + "/rest")
            result = adapter.fetch(doi=DOI_ALPHA)
        urls = [candidate.url for candidate in result.candidates]
        self.assertEqual(urls[0], "https://pmc-oa-opendata.s3.amazonaws.com"
                                  "/PMC3845118.1/PMC3845118.1.pdf")
        self.assertEqual(urls[1], "https://europepmc.org/backend/ptpmcrender.fcgi"
                                  "?accid=PMC3845118&blobtype=pdf")
        self.assertNotIn("https://pmc.ncbi.nlm.nih.gov/articles/PMC3845118/pdf/", urls)

    def test_semantic_scholar_emits_the_s3_mirror_not_the_backup_page(self):
        payload = {"openAccessPdf": {"url": "https://example.org/oa/paper.pdf"},
                   "externalIds": {"PubMedCentral": "PMC3845118"}}
        with LocalServer({"/graph/v1/paper/": json_route(payload)}) as server:
            adapter = SemanticScholarOAAdapter(HttpTransport(timeout=5),
                                               base_url=server.base + "/graph/v1",
                                               api_key="")
            result = adapter.fetch(doi=DOI_ALPHA)
        urls = [candidate.url for candidate in result.candidates]
        self.assertIn("https://pmc-oa-opendata.s3.amazonaws.com"
                      "/PMC3845118.1/PMC3845118.1.pdf", urls)
        self.assertIn("https://europepmc.org/backend/ptpmcrender.fcgi"
                      "?accid=PMC3845118&blobtype=pdf", urls)
        self.assertNotIn("https://pmc.ncbi.nlm.nih.gov/articles/PMC3845118/pdf/", urls)

    def test_bmc_counter_and_track_links_become_content_pdf(self):
        self.assertEqual(
            src._normalize_one("https://www.biomedcentral.com/counter/pdf/10.1186/s12859-020-1"),
            ("https://www.biomedcentral.com/content/pdf/10.1186/s12859-020-1.pdf", "oa_pdf"))
        self.assertEqual(
            src._normalize_one("https://genomebiology.biomedcentral.com/track/pdf/10.1186/s13059-1"),
            ("https://genomebiology.biomedcentral.com/content/pdf/10.1186/s13059-1.pdf",
             "oa_pdf"))

    def test_core_ranks_after_open_repositories_but_before_wiley(self):
        rows = rank_candidates([
            Candidate("x", "https://onlinelibrary.wiley.com/doi/pdf/10.1/a", note="oa_pdf"),
            Candidate("x", "https://core.ac.uk/download/pdf/1.pdf", note="oa_pdf"),
            Candidate("x", "https://eprints.soton.ac.uk/1/1/paper.pdf", note="oa_pdf"),
            Candidate("x", "https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC1&blobtype=pdf",
                      note="pmc_pdf"),
        ])
        urls = [candidate.url for candidate in rows]
        self.assertTrue(urls[0].startswith("https://europepmc.org/"), urls)
        self.assertIn("eprints", urls[1], "机构库必须排在聚合站与出版商之前")
        # core.ac.uk 与高风控出版商同属"最后再试"的一档
        self.assertEqual({url.split("/")[2] for url in urls[2:]},
                         {"core.ac.uk", "onlinelibrary.wiley.com"}, urls)


class SkippedErrorCodeTests(unittest.TestCase):
    def test_skipped_no_key_has_chinese_explanation(self):
        text = explain_error_code("SKIPPED_NO_KEY")
        self.assertRegex(text, r"[\u4e00-\u9fff]")
        self.assertFalse(text.startswith("未识别的失败码"))
        self.assertIn("Key", text)


if __name__ == "__main__":
    unittest.main()
