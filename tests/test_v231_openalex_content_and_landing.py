"""V2.3.1：OpenAlex 官方全文托管 + Internet Archive + 落地页 citation_pdf_url 轻提取。

全部 HTTP 只连测试自己起的 ``127.0.0.1`` 服务；没有任何真实外网请求。
"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from litman.acquisition.downloader import DownloadOutcome, StreamDownloader  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    HttpTransport,
    InternetArchiveOAAdapter,
    OpenAlexContentAdapter,
    SourceResult,
    extract_landing_pdf_urls,
    rank_candidates,
)
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery import BibRecord, doi_storage  # noqa: E402
from litman.pipeline import execute_bib_records  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402

DOI_ALPHA = "10.1234/alpha"
TITLE_ALPHA = "Chromatin assembly pathways in dividing cells"
KEY = "OPENALEX-SECRET-KEY"


# --------------------------------------------------------------------------- #
# 本地 HTTP 夹具（记录每个请求的路径与请求头）
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音
        pass

    def do_GET(self):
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

    def hits(self, prefix: str) -> int:
        return len([row for row in self.requests if row["path"].startswith(prefix)])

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
# 1. OpenAlex 官方全文托管
# --------------------------------------------------------------------------- #
class OpenAlexContentTests(unittest.TestCase):
    def _adapter(self, server, **kwargs):
        kwargs.setdefault("api_key", KEY)
        return OpenAlexContentAdapter(HttpTransport(timeout=5),
                                      base_url=server.base, **kwargs)

    def test_disabled_without_key(self):
        adapter = OpenAlexContentAdapter(HttpTransport(timeout=5),
                                         base_url="http://127.0.0.1:1",
                                         api_key="")
        self.assertFalse(adapter.enabled)
        result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "SKIPPED_NO_KEY")
        self.assertTrue(result.skipped)
        self.assertEqual(result.candidates, [])

    def test_key_goes_in_header_and_url_stays_clean(self):
        payload = {"id": "https://openalex.org/W1", "doi": "https://doi.org/" + DOI_ALPHA,
                   "has_content": {"pdf": True},
                   "content_urls": {"pdf": "https://content.openalex.org/works/W1.pdf"}}
        with LocalServer({"/works/": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
            sent = server.requests[0]
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertEqual(header_of(sent["headers"], "Authorization"), "Bearer " + KEY)
        self.assertNotIn(KEY, sent["path"])
        self.assertEqual(result.candidates[0].url,
                         "https://content.openalex.org/works/W1.pdf")
        self.assertEqual(result.candidates[0].note, "openalex_content_pdf")
        self.assertNotIn(KEY, json.dumps([c.as_safe_dict() for c in result.candidates]))

    def test_doi_mismatch_is_rejected(self):
        payload = {"doi": "https://doi.org/10.9999/other", "has_content": {"pdf": True},
                   "content_urls": {"pdf": "https://content.openalex.org/x.pdf"}}
        with LocalServer({"/works/": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "DOI_MISMATCH")
        self.assertEqual(result.candidates, [])

    def test_no_hosted_pdf_yields_no_candidate(self):
        payload = {"doi": "https://doi.org/" + DOI_ALPHA,
                   "has_content": {"pdf": False}, "content_urls": {}}
        with LocalServer({"/works/": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "NO_OA_CANDIDATE")
        self.assertEqual(result.candidates, [])

    def test_factory_reads_key_through_whitelist(self):
        from litman.acquisition.builtin_sources import openalex_content as module
        from litman.acquisition.source_sdk import SourceContext

        class _Transport:
            mode = "TEST"

            def open_stream(self, url, headers=None):  # noqa: ARG002
                raise RuntimeError("no network in this test")

        with mock.patch.dict(os.environ, {"OPENALEX_API_KEY": ""}):
            adapter = module.create_source(SourceContext(
                _Transport(), allowed_env=module.PLUGIN_MANIFEST["required_env"],
                source_name="openalex_content"))
        self.assertFalse(adapter.enabled)


# --------------------------------------------------------------------------- #
# 2. 下载器：只对 OpenAlex 全文域附加鉴权头
# --------------------------------------------------------------------------- #
@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class ScopedAuthorizationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))
        self.config = PortableConfig()
        self.db = Database(self.paths.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.base / "lib"))
        (self.base / "lib").mkdir(exist_ok=True)
        self.job = self.db.create_job("lib-a", "ACQUIRE")
        self.item = self.db.add_job_item(self.job, DOI_ALPHA, "stub")
        self.pdf = make_pdf(self.base / "p.pdf",
                            ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020", TITLE_ALPHA])

    def _downloader(self, hosts):
        workspace = TempWorkspace(self.paths, self.config)
        return StreamDownloader(workspace, self.db, self.config, sleep=lambda _s: None,
                                openalex_content_hosts=hosts)

    def test_authorization_header_is_put_on_the_wire(self):
        body = self.pdf.read_bytes()
        with LocalServer({"/": (200, "application/pdf", body)}) as server:
            downloader = self._downloader(("127.0.0.1",))
            with mock.patch.dict(os.environ, {"OPENALEX_API_KEY": KEY}):
                outcome = downloader.download(
                    job_id=self.job, item_id=self.item, library_id="lib-a",
                    doi=DOI_ALPHA, url=server.base + "/content.pdf",
                    source="openalex_content")
            self.assertTrue(outcome.ok, outcome)
            self.assertEqual(header_of(server.requests[0]["headers"], "Authorization"),
                             "Bearer " + KEY)

    def test_authorization_scope_is_host_limited(self):
        """默认只认 content.openalex.org；其它任何主机（含 API 域与第三方）都没有头。"""
        downloader = self._downloader(None)      # None → 生产默认值
        with mock.patch.dict(os.environ, {"OPENALEX_API_KEY": KEY}):
            self.assertEqual(
                downloader._content_authorization(
                    "https://content.openalex.org/works/W1.pdf"),
                "Bearer " + KEY)
            for url in ("https://api.openalex.org/works/doi:10.1/x",
                        "https://onlinelibrary.wiley.com/doi/pdf/10.1/a",
                        "https://repo.example.org/paper.pdf",
                        "http://127.0.0.1:9/paper.pdf",
                        "not-a-url"):
                self.assertIsNone(downloader._content_authorization(url), url)
        with mock.patch.dict(os.environ, {"OPENALEX_API_KEY": ""}):
            self.assertIsNone(downloader._content_authorization(
                "https://content.openalex.org/works/W1.pdf"), "没有 Key 就不该有头")

    def test_no_key_no_header_and_no_leak_into_db_or_meta(self):
        body = self.pdf.read_bytes()
        with LocalServer({"/": (200, "application/pdf", body)}) as server:
            downloader = self._downloader(("127.0.0.1",))
            with mock.patch.dict(os.environ, {"OPENALEX_API_KEY": ""}):
                outcome = downloader.download(
                    job_id=self.job, item_id=self.item, library_id="lib-a",
                    doi=DOI_ALPHA, url=server.base + "/content.pdf")
            self.assertTrue(outcome.ok, outcome)
            self.assertEqual(header_of(server.requests[0]["headers"], "Authorization"), "")

        rows = self.db._conn.execute(
            "SELECT candidate_json FROM source_attempts").fetchall()
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn(KEY, row["candidate_json"])
            self.assertNotIn("Authorization", row["candidate_json"])
        for meta in self.paths.temp.rglob("*.meta.json"):
            self.assertNotIn(KEY, meta.read_text(encoding="utf-8"))
            self.assertNotIn("Authorization", meta.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# 3. Internet Archive
# --------------------------------------------------------------------------- #
class InternetArchiveTests(unittest.TestCase):
    def _adapter(self, server):
        return InternetArchiveOAAdapter(HttpTransport(timeout=5), base_url=server.base)

    def test_exact_doi_match_returns_pdf_download_links(self):
        search = {"response": {"docs": [
            {"identifier": "noise-item", "doi": "10.9999/other"},
            {"identifier": "matched-item", "external-identifier": ["doi:" + DOI_ALPHA]},
        ]}}
        metadata = {"files": [
            {"name": "matched-item_text.pdf"},
            {"name": "matched-item.pdf"},
            {"name": "matched-item_djvu.txt"},
            {"name": "cover.jpg"},
        ]}
        with LocalServer({"/advancedsearch.php": json_route(search),
                          "/metadata/": json_route(metadata)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
            meta_hits = [row["path"] for row in server.requests
                         if row["path"].startswith("/metadata/")]
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        urls = [candidate.url for candidate in result.candidates]
        self.assertEqual(urls[0], "http://127.0.0.1:%d/download/matched-item/matched-item.pdf"
                         % server.server.server_address[1])
        self.assertTrue(all(url.endswith(".pdf") for url in urls), urls)
        self.assertEqual(len(meta_hits), 1, "只应查询命中的 item，不查噪声")
        self.assertIn("matched-item", meta_hits[0])

    def test_search_noise_without_exact_doi_is_rejected(self):
        search = {"response": {"docs": [
            {"identifier": "mentions-only", "doi": "10.9999/other"},
            {"identifier": "mentions-prefix", "external-identifier": [DOI_ALPHA + "x"]},
        ]}}
        with LocalServer({"/advancedsearch.php": json_route(search)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
            meta_calls = [r for r in server.requests if r["path"].startswith("/metadata/")]
        self.assertEqual(result.code, "NO_OA_CANDIDATE")
        self.assertEqual(result.candidates, [])
        self.assertEqual(meta_calls, [], "没有精确 DOI 命中就不该再查 metadata")

    def test_item_without_pdf_is_no_candidate(self):
        search = {"response": {"docs": [{"identifier": "item-1", "doi": DOI_ALPHA}]}}
        with LocalServer({"/advancedsearch.php": json_route(search),
                          "/metadata/": json_route({"files": [{"name": "a.txt"}]})}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "NO_OA_CANDIDATE")
        self.assertEqual(result.candidates, [])


# --------------------------------------------------------------------------- #
# 4. 落地页轻提取
# --------------------------------------------------------------------------- #
class LandingExtractionTests(unittest.TestCase):
    HTML = ("<html><head>"
            "<meta name='citation_pdf_url' content='/content/paper.pdf'>"
            "<link rel='alternate' type='application/pdf' href='https://repo.example.org/b.pdf'>"
            "</head><body>"
            "<a href='/files/c.pdf'>pdf</a>"
            "<a href='https://evil.example.net/x.pdf'>cross-host</a>"
            "<a href='/about'>about</a>"
            "</body></html>")

    def test_priorities_and_absolute_urls(self):
        urls = extract_landing_pdf_urls(self.HTML, "https://journal.example.org/article/1")
        self.assertEqual(urls, ["https://journal.example.org/content/paper.pdf",
                                "https://repo.example.org/b.pdf",
                                "https://journal.example.org/files/c.pdf"])

    def test_cross_host_anchor_and_non_pdf_are_dropped(self):
        urls = extract_landing_pdf_urls(self.HTML, "https://journal.example.org/article/1",
                                        limit=10)
        self.assertNotIn("https://evil.example.net/x.pdf", urls)
        self.assertFalse(any(url.endswith("/about") for url in urls))

    def test_limit_dedup_and_sanitise(self):
        html = ("<meta name='citation_pdf_url' content='https://x.org/a.pdf?api_key=SECRET'>"
                "<meta property='citation_pdf_url' content='https://x.org/a.pdf'>")
        urls = extract_landing_pdf_urls(html, "https://x.org/landing", limit=1)
        self.assertEqual(urls, ["https://x.org/a.pdf"])
        self.assertNotIn("SECRET", json.dumps(urls))

    def test_empty_and_garbage_input(self):
        self.assertEqual(extract_landing_pdf_urls("", "https://x.org"), [])
        self.assertEqual(extract_landing_pdf_urls("<not html", "https://x.org"), [])
        self.assertEqual(extract_landing_pdf_urls("abc", "not-a-url"), [])


# --------------------------------------------------------------------------- #
# 5. 流水线：落地页一次展开 + 出版商不展开 + 不递归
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
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.lib))

    def _record(self):
        return BibRecord(doi=DOI_ALPHA, title=TITLE_ALPHA, first_author_family="Smith",
                         year=2020, confirmation_status="confirmed", tier="A")

    class _Chain:
        def __init__(self, candidates):
            self.candidates = candidates

        def collect_candidates(self, doi, *, target="A", batch_id=None, item_id="0"):
            return list(self.candidates), []

    class _StubDownloader:
        def __init__(self, outcomes, html_map=None):
            self.outcomes = outcomes
            self.html_map = html_map or {}
            self.calls = []
            self.peeked = []

        def download(self, *, job_id, item_id, library_id, doi, url, source="stub"):
            self.calls.append(url)
            return self.outcomes.get(url, DownloadOutcome(False, "FORBIDDEN",
                                                          http_status=403))

        def peek_text(self, url, **kwargs):  # noqa: ARG002
            self.peeked.append(url)
            return self.html_map.get(url)


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class LandingExpansionPipelineTests(_DbCase):
    def test_html_landing_expands_once_and_archives(self):
        pdf = make_pdf(self.base / "paper.pdf",
                       ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020", TITLE_ALPHA])
        with LocalServer({"/paper.pdf": (200, "application/pdf", pdf.read_bytes())}) as server:
            html = ("<html><head><meta name='citation_pdf_url' content='%s/paper.pdf'>"
                    "</head><body>landing</body></html>" % server.base)
            routes = {"/landing": (200, "text/html; charset=utf-8", html.encode("utf-8")),
                      "/paper.pdf": (200, "application/pdf", pdf.read_bytes())}
            server.server.cfg["routes"].update(routes)
            chain = self._Chain([Candidate("europepmc", server.base + "/landing",
                                           doi=DOI_ALPHA, note="oa_landing")])
            result = execute_bib_records(self.db, self.paths, self.config, "lib-a",
                                         [self._record()], source_chain=chain,
                                         allow_network=True)
            landing_hits = server.hits("/landing")
            paper_hits = server.hits("/paper.pdf")
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 1)
        self.assertEqual(paper_hits, 1)
        self.assertEqual(landing_hits, 2, "一次下载尝试 + 一次轻提取")

    def test_publisher_html_is_never_expanded(self):
        url = "https://onlinelibrary.wiley.com/doi/10.1234/alpha"
        chain = self._Chain([Candidate("openalex", url, doi=DOI_ALPHA, note="oa_landing")])
        downloader = self._StubDownloader(
            {url: DownloadOutcome(False, "HTML_NOT_PDF", http_status=200, reason="text/html")},
            {url: "<meta name='citation_pdf_url' content='https://e.org/a.pdf'>"})
        result = execute_bib_records(self.db, self.paths, self.config, "lib-a",
                                     [self._record()], source_chain=chain,
                                     downloader=downloader, allow_network=True)
        self.assertEqual(downloader.peeked, [], "出版商 HTML 不展开")
        self.assertEqual(result.counts["failed"], 1)
        self.assertEqual(result.items[0]["error_code"], "HTML_NOT_PDF")

    def test_expansion_never_recurses(self):
        first = "https://repo.example.org/landing-1"
        second = "https://repo.example.org/landing-2"
        chain = self._Chain([Candidate("openaire", first, doi=DOI_ALPHA, note="oa_landing")])
        downloader = self._StubDownloader(
            {first: DownloadOutcome(False, "HTML_NOT_PDF", http_status=200),
             second: DownloadOutcome(False, "HTML_NOT_PDF", http_status=200)},
            {first: "<meta name='citation_pdf_url' content='%s'>" % second,
             second: "<meta name='citation_pdf_url' content='%s'>"
                     % "https://repo.example.org/landing-3"})
        result = execute_bib_records(self.db, self.paths, self.config, "lib-a",
                                     [self._record()], source_chain=chain,
                                     downloader=downloader, allow_network=True)
        self.assertEqual(downloader.peeked, [first], "只展开第一跳，绝不递归")
        self.assertIn(second, downloader.calls, "展开出来的链接必须真的被尝试")
        self.assertEqual(result.counts["failed"], 1)

    def test_expansion_respects_mirror_cap(self):
        from litman.pipeline import orchestrator

        chain = self._Chain([
            Candidate("x", "https://repo.example.org/p%d" % index, doi=DOI_ALPHA,
                      note="repo_pdf")
            for index in range(orchestrator.MAX_MIRRORS)
        ])
        downloader = self._StubDownloader({})
        result = execute_bib_records(self.db, self.paths, self.config, "lib-a",
                                     [self._record()], source_chain=chain,
                                     downloader=downloader, allow_network=True)
        self.assertLessEqual(len(downloader.calls), orchestrator.MAX_MIRRORS)
        self.assertEqual(result.counts["failed"], 1)


# --------------------------------------------------------------------------- #
# 6. 排序
# --------------------------------------------------------------------------- #
class RankingTests(unittest.TestCase):
    def test_openalex_content_outranks_publishers_and_repositories(self):
        rows = rank_candidates([
            Candidate("x", "https://onlinelibrary.wiley.com/doi/pdf/10.1/a", note="oa_pdf"),
            Candidate("x", "https://eprints.soton.ac.uk/1/1/paper.pdf", note="oa_pdf"),
            Candidate("openalex_content", "https://content.openalex.org/works/W1.pdf",
                      note="openalex_content_pdf"),
        ])
        self.assertTrue(rows[0].url.startswith("https://content.openalex.org/"), rows)
        self.assertIn("eprints", rows[1].url)
        self.assertIn("wiley", rows[2].url)

    def test_archive_org_ranks_as_open_repository(self):
        from litman.acquisition.sources import candidate_priority

        candidate = Candidate("internet_archive",
                              "https://archive.org/download/item/paper.pdf", note="oa_pdf")
        self.assertEqual(candidate_priority(candidate), 1)


if __name__ == "__main__":
    unittest.main()
