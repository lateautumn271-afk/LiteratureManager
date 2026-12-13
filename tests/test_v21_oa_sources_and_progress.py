"""V2.1-T1：合法 OA 多源扩容、HTML 快跳、GROBID 回环直连、作业进度与日志（纯离线）。

全部 HTTP 交互都指向测试自己起的 ``127.0.0.1`` 服务；没有任何真实外网请求。
PDF 由 pymupdf 现场合成，随临时目录销毁，不入库。
"""

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.request

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from litman.acquisition.downloader import StreamDownloader  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    EuropePMCSourceAdapter,
    HttpTransport,
    SemanticScholarOAAdapter,
    UnpaywallSourceAdapter,
    normalize_candidate_urls,
    rank_candidates,
    sanitize_url,
)
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery import BibRecord, doi_storage  # noqa: E402
from litman.discovery import pdf_grobid  # noqa: E402
from litman.pipeline import execute_bib_records, explain_error_code  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402

DOI_ALPHA = "10.1234/alpha"
DOI_BETA = "10.1234/beta"
TITLE_ALPHA = "Chromatin assembly pathways in dividing cells"


# --------------------------------------------------------------------------- #
# 本地 HTTP 夹具（只监听 127.0.0.1，端口随机）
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

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self._serve()


class LocalServer:
    """把若干路由挂在一个 127.0.0.1 服务上，并记录每次请求。"""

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

    @property
    def hits(self) -> int:
        return len(self.server.cfg["requests"])

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def json_route(payload):
    body = json.dumps(payload).encode("utf-8")
    return 200, "application/json", body


def header_of(headers, name) -> str:
    """HTTP 头名大小写不敏感（urllib 会把 x-api-key 写成 X-api-key）。"""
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
# 1. Europe PMC
# --------------------------------------------------------------------------- #
class EuropePMCTests(unittest.TestCase):
    def _adapter(self, server, **kwargs):
        return EuropePMCSourceAdapter(HttpTransport(timeout=5),
                                      base_url=server.base + "/rest", **kwargs)

    def test_pmcid_becomes_pmc_pdf_link(self):
        payload = {"resultList": {"result": [{
            "id": "3845118", "source": "MED", "pmcid": "PMC3845118",
            "doi": "10.1234/ALPHA",  # 大小写不同也必须认
            "fullTextUrlList": {"fullTextUrl": [
                {"availability": "Open access", "availabilityCode": "OA",
                 "documentStyle": "pdf", "site": "Europe_PMC",
                 "url": "https://europepmc.org/articles/PMC3845118?pdf=render"},
            ]},
        }]}}
        with LocalServer({"/rest/search": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        urls = [candidate.url for candidate in result.candidates]
        self.assertEqual(result.candidates[0].note, "pmc_pdf", "PMC 直链必须排在最前")
        self.assertIn("https://europepmc.org/backend/ptpmcrender.fcgi"
                      "?accid=PMC3845118&blobtype=pdf", urls)
        self.assertTrue({candidate.note for candidate in result.candidates}
                        <= {"pmc_pdf", "oa_pdf"})
        query = server.requests[0]["path"]
        self.assertIn("resultType=core", query)
        self.assertIn("10.1234%2Falpha", query)

    def test_dirty_entry_with_other_doi_is_rejected(self):
        payload = {"resultList": {"result": [{
            "id": "999", "pmcid": "PMC999999", "doi": "10.9999/other-work",
            "fullTextUrlList": {"fullTextUrl": []},
        }]}}
        with LocalServer({"/rest/search": json_route(payload)}) as server:
            result = self._adapter(server).fetch(doi=DOI_ALPHA)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "DOI_MISMATCH")
        self.assertEqual(result.candidates, [], "DOI 不一致的条目绝不能变成候选")


# --------------------------------------------------------------------------- #
# 2. Unpaywall
# --------------------------------------------------------------------------- #
class UnpaywallTests(unittest.TestCase):
    def setUp(self):
        for name in ("UNPAYWALL_EMAIL", "LM_UNPAYWALL_EMAIL"):
            self.addCleanup(os.environ.pop, name, None)
            os.environ.pop(name, None)

    def test_disabled_without_email_and_never_fakes_one(self):
        adapter = UnpaywallSourceAdapter(HttpTransport(timeout=5),
                                         base_url="http://127.0.0.1:1/v2")
        self.assertFalse(adapter.enabled, "没有邮箱必须保持禁用")
        result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "SKIPPED_NO_EMAIL")
        self.assertTrue(result.skipped)
        self.assertEqual(result.candidates, [])

    def test_url_for_pdf_extracted_and_email_never_leaks(self):
        payload = {"doi": "10.1234/alpha", "is_oa": True,
                   "best_oa_location": {"url_for_pdf": "https://hal.science/hal-01234567/document",
                                        "url_for_landing_page": "https://hal.science/hal-01234567"},
                   "oa_locations": [
                       {"url_for_landing_page": "https://example.org/landing"},
                       {"url_for_pdf": "https://zenodo.org/records/1/files/x.pdf"},
                   ]}
        email = "researcher@example.org"
        with LocalServer({"/v2/": json_route(payload)}) as server:
            adapter = UnpaywallSourceAdapter(HttpTransport(timeout=5),
                                             base_url=server.base + "/v2", email=email)
            self.assertTrue(adapter.enabled)
            result = adapter.fetch(doi=DOI_ALPHA)
            requested = server.requests[0]["path"]
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        urls = [candidate.url for candidate in result.candidates]
        self.assertIn("https://zenodo.org/records/1/files/x.pdf", urls)
        self.assertIn("https://hal.science/hal-01234567/document", urls)
        self.assertTrue(all("landing" not in url for url in urls), "纯 HTML 落地页不当 PDF")
        self.assertIn("email=", requested, "邮箱只出现在请求里")
        for url in urls:
            self.assertNotIn(email, url)
        self.assertNotIn(email, json.dumps([c.as_safe_dict() for c in result.candidates]))
        self.assertNotIn("email", sanitize_url("https://api.unpaywall.org/v2/10.1/x?email=%s" % email))


# --------------------------------------------------------------------------- #
# 3. Semantic Scholar
# --------------------------------------------------------------------------- #
class SemanticScholarTests(unittest.TestCase):
    def test_open_access_pdf_pmc_and_arxiv_ids(self):
        payload = {"openAccessPdf": {"url": "https://example.org/oa/paper.pdf"},
                   "externalIds": {"PubMedCentral": "PMC3845118", "ArXiv": "2101.00001"}}
        api_key = "SECRET-S2-KEY"
        with LocalServer({"/graph/v1/paper/": json_route(payload)}) as server:
            adapter = SemanticScholarOAAdapter(HttpTransport(timeout=5),
                                               base_url=server.base + "/graph/v1",
                                               api_key=api_key)
            result = adapter.fetch(doi=DOI_ALPHA)
            sent = server.requests[0]
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        urls = [candidate.url for candidate in result.candidates]
        self.assertIn("https://example.org/oa/paper.pdf", urls)
        self.assertIn("https://europepmc.org/backend/ptpmcrender.fcgi"
                      "?accid=PMC3845118&blobtype=pdf", urls)
        self.assertIn("https://arxiv.org/pdf/2101.00001.pdf", urls)
        # 密钥只走请求头，绝不入 URL / Candidate / 可落库字典
        self.assertEqual(header_of(sent["headers"], "x-api-key"), api_key)
        self.assertNotIn(api_key, sent["path"])
        self.assertNotIn(api_key, json.dumps([c.as_safe_dict() for c in result.candidates]))


# --------------------------------------------------------------------------- #
# 4. 归一化 + 排序 + 去重
# --------------------------------------------------------------------------- #
class NormalizeAndRankTests(unittest.TestCase):
    def test_landing_pages_become_direct_links(self):
        rows = normalize_candidate_urls([
            Candidate("openalex", "https://pmc.ncbi.nlm.nih.gov/articles/PMC3845118/",
                      doi=DOI_ALPHA, note="oa_landing"),
            Candidate("openalex", "https://hal.science/hal-01234567", doi=DOI_ALPHA,
                      note="oa_landing"),
            Candidate("openalex", "https://arxiv.org/abs/2101.00001", doi=DOI_ALPHA,
                      note="oa_landing"),
        ])
        by_note = {candidate.note: candidate.url for candidate in rows}
        self.assertEqual(by_note["pmc_pdf"],
                         "https://europepmc.org/backend/ptpmcrender.fcgi"
                         "?accid=PMC3845118&blobtype=pdf")
        self.assertEqual(by_note["repo_pdf"], "https://hal.science/hal-01234567/document")
        self.assertEqual(by_note["arxiv_pdf"], "https://arxiv.org/pdf/2101.00001.pdf")

    def test_plain_html_landing_is_dropped(self):
        rows = normalize_candidate_urls([
            Candidate("openalex", "https://www.semanticscholar.org/paper/abc",
                      doi=DOI_ALPHA, note="oa_landing"),
            Candidate("openalex", "https://example.org/paper.pdf", doi=DOI_ALPHA, note="oa_pdf"),
        ])
        self.assertEqual([candidate.url for candidate in rows],
                         ["https://example.org/paper.pdf"])

    def test_open_repositories_rank_before_publishers(self):
        rows = rank_candidates([
            Candidate("x", "https://onlinelibrary.wiley.com/doi/pdf/10.1/a", note="oa_pdf"),
            Candidate("x", "https://www.sciencedirect.com/science/article/pii/S1", note="oa_pdf"),
            Candidate("x", "https://zenodo.org/records/1/files/a.pdf", note="oa_pdf"),
            Candidate("x", "https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC1&blobtype=pdf",
                      note="pmc_pdf"),
            Candidate("x", "https://arxiv.org/pdf/2101.00001.pdf", note="arxiv_pdf"),
            Candidate("x", "https://zenodo.org/records/1/files/a.pdf", note="oa_pdf"),  # 重复
        ])
        urls = [candidate.url for candidate in rows]
        self.assertEqual(len(urls), 5, "按归一化 URL 去重")
        self.assertTrue(urls[0].startswith("https://europepmc.org/"), urls)
        self.assertTrue(urls[1].startswith("https://arxiv.org/"), urls)
        self.assertIn("zenodo.org", urls[2])
        self.assertTrue(urls[-1].startswith(("https://onlinelibrary.wiley.com",
                                             "https://www.sciencedirect.com")), urls)


# --------------------------------------------------------------------------- #
# 5. 下载器：HTML 快跳 + 多源自动换镜像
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


class HtmlSkipDownloadTests(_DbCase):
    def _downloader(self):
        workspace = TempWorkspace(self.paths, self.config)
        return StreamDownloader(workspace, self.db, self.config, sleep=lambda _s: None)

    def _job_item(self):
        job = self.db.create_job("lib-a", "ACQUIRE")
        return job, self.db.add_job_item(job, DOI_ALPHA, "stub")

    def test_html_content_type_fails_fast_without_writing(self):
        job, item = self._job_item()
        page = b"<!DOCTYPE html><html><body>Access denied</body></html>"
        with LocalServer({"/landing": (200, "text/html; charset=utf-8", page)}) as server:
            downloader = self._downloader()
            outcome = downloader.download(job_id=job, item_id=item, library_id="lib-a",
                                          doi=DOI_ALPHA, url=server.base + "/landing",
                                          source="stub")
            self.assertEqual(server.hits, 1, "HTML_NOT_PDF 不可重试")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "HTML_NOT_PDF")
        self.assertIn("text/html", outcome.reason)
        self.assertFalse(list(self.paths.temp.rglob("*.part*")), "不得留下临时槽")
        rows = self.db._conn.execute(
            "SELECT error_type FROM source_attempts").fetchall()
        self.assertEqual([row["error_type"] for row in rows], ["HTML_NOT_PDF"])

    def test_html_body_behind_pdf_content_type_is_rejected(self):
        job, item = self._job_item()
        body = b"<html><body>Please verify you are human</body></html>"
        with LocalServer({"/fake.pdf": (200, "application/pdf", body)}) as server:
            outcome = self._downloader().download(
                job_id=job, item_id=item, library_id="lib-a", doi=DOI_ALPHA,
                url=server.base + "/fake.pdf", source="stub")
        self.assertEqual(outcome.code, "HTML_NOT_PDF")
        self.assertEqual(outcome.reason, "html body")
        self.assertFalse(list(self.paths.temp.rglob("*.part*")))


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class MultiMirrorPipelineTests(_DbCase):
    class _Chain:
        """依次给出 HTML 落地页与真实 PDF 的聚合链替身。"""

        def __init__(self, mapping):
            self.mapping = {key.casefold(): value for key, value in mapping.items()}

        def collect_candidates(self, doi, *, target="A", batch_id=None, item_id="0"):
            return list(self.mapping.get(doi.casefold(), ())), []

    def test_html_candidate_is_skipped_and_second_mirror_archives(self):
        pdf = make_pdf(self.base / "mirror.pdf",
                       ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020", TITLE_ALPHA])
        with LocalServer({
            "/landing": (200, "text/html", b"<html><body>publisher page</body></html>"),
            "/paper.pdf": (200, "application/pdf", pdf.read_bytes()),
        }) as server:
            chain = self._Chain({DOI_ALPHA: [
                Candidate("openalex", server.base + "/landing", doi=DOI_ALPHA,
                          note="oa_landing"),
                Candidate("europepmc", server.base + "/paper.pdf", doi=DOI_ALPHA,
                          note="pmc_pdf"),
            ]})
            record = BibRecord(doi=DOI_ALPHA, title=TITLE_ALPHA, first_author_family="Smith",
                               year=2020, confirmation_status="confirmed", tier="A")
            result = execute_bib_records(self.db, self.paths, self.config, "lib-a", [record],
                                         source_chain=chain, allow_network=True)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(result.stage, "COMPLETED")
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 1)
        codes = [row["error_type"] for row in self.db._conn.execute(
            "SELECT error_type FROM source_attempts ORDER BY id").fetchall()]
        self.assertEqual(codes[0], "HTML_NOT_PDF", "HTML 候选应留下可追溯的失败记录")
        self.assertIn(None, codes, "第二个镜像的成功下载不写错误码")


# --------------------------------------------------------------------------- #
# 6. GROBID 回环直连（配了假代理也照样连得上）
# --------------------------------------------------------------------------- #
class GrobidLoopbackTests(unittest.TestCase):
    TEI = (b"<?xml version='1.0' encoding='UTF-8'?><TEI xmlns='http://www.tei-c.org/ns/1.0'>"
           b"<text><body><listBibl><biblStruct><analytic><title level='a'>A paper</title>"
           b"</analytic></biblStruct></listBibl></body></text></TEI>")

    def setUp(self):
        self._saved_env = {name: os.environ.get(name)
                           for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY",
                                        "https_proxy", "NO_PROXY", "no_proxy")}
        for name in self._saved_env:
            self.addCleanup(self._restore_env, name)
        # 装一个指向死端口的默认 opener：任何"走系统代理"的请求都会立刻失败。
        urllib.request.install_opener(urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": "http://127.0.0.1:1",
                                         "https": "http://127.0.0.1:1"})))
        self.addCleanup(urllib.request.install_opener, urllib.request.build_opener())
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["http_proxy"] = "http://127.0.0.1:1"
        os.environ.pop("NO_PROXY", None)
        os.environ.pop("no_proxy", None)

    def _restore_env(self, name):
        value = self._saved_env.get(name)
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

    def test_is_alive_bypasses_proxy_for_loopback(self):
        with LocalServer({"/api/isalive": (200, "text/plain", b"true")}) as server:
            self.assertTrue(pdf_grobid.is_alive(server.base, timeout=3.0))
            self.assertTrue(pdf_grobid.is_alive(
                server.base.replace("127.0.0.1", "localhost"), timeout=3.0))
        self.assertEqual(pdf_grobid.DEFAULT_BASE, "http://127.0.0.1:8070")

    def test_parse_citations_bypasses_proxy_for_loopback(self):
        with LocalServer({"/api/processCitationList": (200, "application/xml", self.TEI)}) as server:
            refs = pdf_grobid.parse_citations(["Smith J. A paper. 2020."], base=server.base)
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["title"], "A paper")

    def test_non_loopback_still_uses_default_transport(self):
        self.assertFalse(pdf_grobid.is_alive("http://127.0.0.1:1/none", timeout=0.5))


# --------------------------------------------------------------------------- #
# 7. 进度回调 / jobs.stage / 运行日志 / 中文错误码
# --------------------------------------------------------------------------- #
@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class ProgressAndLoggingTests(_DbCase):
    class _Chain:
        def __init__(self, mapping):
            self.mapping = {key.casefold(): value for key, value in mapping.items()}

        def collect_candidates(self, doi, *, target="A", batch_id=None, item_id="0"):
            return list(self.mapping.get(doi.casefold(), ())), []

    def _record(self, doi, title=TITLE_ALPHA):
        return BibRecord(doi=doi, title=title, first_author_family="Smith", year=2020,
                         confirmation_status="confirmed", tier="A")

    def _job_row(self, job_id):
        return self.db._conn.execute(
            "SELECT state, stage FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def test_progress_events_stage_and_log_summary(self):
        pdf = make_pdf(self.base / "progress.pdf",
                       ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020", TITLE_ALPHA])
        events = []
        with LocalServer({
            "/paper.pdf": (200, "application/pdf", pdf.read_bytes()),
            "/forbidden": (403, "text/plain", b"forbidden"),
        }) as server:
            chain = self._Chain({
                DOI_ALPHA: [Candidate("stub", server.base + "/paper.pdf", doi=DOI_ALPHA,
                                      note="direct")],
                DOI_BETA: [Candidate("stub", server.base + "/forbidden", doi=DOI_BETA,
                                     note="direct")],
            })
            result = execute_bib_records(
                self.db, self.paths, self.config, "lib-a",
                [self._record(DOI_ALPHA), self._record(DOI_BETA, "Beta assembly")],
                source_chain=chain, allow_network=True, on_progress=events.append)

        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(result.counts["failed"], 1, result.items)
        self.assertTrue(events, "必须触发进度回调")
        # Wave 38A：事件多了一个**可选**的 ``item`` 键（"这一条刚跑完"的明细）。
        # 加它的目的是让工作线程意外抛错时界面还能保留已经跑出来的条目——旧行为
        # 只在成功收尾时一次性填 items，一崩就是"无条目"。七个核心字段一个没变，
        # 所以这里改成"核心字段必须齐、除 item 外不许有别的新键"。
        for event in events:
            self.assertEqual(set(event) - {"item"},
                             {"phase", "index", "total", "doi", "stage",
                              "counts", "detail"})
            self.assertEqual(event["phase"], "stage2")
            self.assertEqual(event["total"], 2)
            if "item" in event:
                self.assertIsInstance(event["item"], dict)
        self.assertEqual(events[0]["stage"], "RUNNING")
        self.assertEqual(events[-1]["stage"], "COMPLETED")
        self.assertEqual(events[-1]["index"], 2)

        row = self._job_row(result.job_id)
        self.assertEqual(row["state"], "DONE")
        self.assertEqual(row["stage"], "COMPLETED", "jobs.stage 不能停在 QUEUED")

        log_path = self.paths.logs / "litman.log"
        self.assertTrue(log_path.is_file(), "作业结束必须写运行日志")
        text = log_path.read_text(encoding="utf-8")
        self.assertIn("pipeline_finished", text)
        self.assertIn("job=%d library=lib-a archived=1" % result.job_id, text)
        self.assertIn("breakdown=FORBIDDEN:1", text)

    def test_callback_failure_does_not_break_the_job(self):
        def boom(_event):
            raise RuntimeError("ui exploded")

        result = execute_bib_records(self.db, self.paths, self.config, "lib-a",
                                     [self._record(DOI_ALPHA)], allow_network=False,
                                     on_progress=boom)
        self.assertEqual(result.stage, "COMPLETED")
        self.assertEqual(result.counts["queued_offline"], 1)

    def test_pause_writes_paused_stage_and_remaining(self):
        result = execute_bib_records(self.db, self.paths, self.config, "lib-a",
                                     [self._record(DOI_ALPHA), self._record(DOI_BETA)],
                                     allow_network=False, should_stop=lambda: True)
        self.assertEqual(result.stage, "PAUSED")
        self.assertEqual(result.counts["remaining"], 2)
        row = self._job_row(result.job_id)
        self.assertEqual(row["state"], "PAUSED")
        self.assertEqual(row["stage"], "PAUSED")

    def test_update_job_state_keeps_stage_when_not_given(self):
        job = self.db.create_job("lib-a", "ACQUIRE", stage="PIPELINE")
        self.db.update_job_state(job, "RUNNING")
        self.assertEqual(self._job_row(job)["stage"], "PIPELINE", "不传 stage 必须保持原值")
        self.db.update_job_state(job, "DONE", stage="COMPLETED")
        self.assertEqual(self._job_row(job)["stage"], "COMPLETED")


class ExplainErrorCodeTests(unittest.TestCase):
    CORE_CODES = ("NO_SOURCE_AVAILABLE", "NO_OA_CANDIDATE", "FORBIDDEN", "HTML_NOT_PDF",
                  "TRANSPORT_ERROR", "HTTP_202", "HTTP_401", "SERVICE_UNAVAILABLE",
                  "INVALID_PDF", "NEED_REVIEW", "E_AUTHOR_MISSING", "E_EXISTING_DAMAGED")

    def test_core_codes_have_chinese_explanations(self):
        for code in self.CORE_CODES:
            text = explain_error_code(code)
            self.assertTrue(text and text.strip(), code)
            self.assertFalse(text.startswith("未识别的失败码"), "%s 缺少中文解释" % code)
            self.assertRegex(text, r"[\u4e00-\u9fff]", "%s 的解释应含中文" % code)

    def test_unknown_and_empty_codes_are_honest(self):
        self.assertIn("未识别的失败码", explain_error_code("E_TOTALLY_NEW"))
        self.assertEqual(explain_error_code(""), "未提供错误码。")
        self.assertIn("HTTP 418", explain_error_code("HTTP_418"))


if __name__ == "__main__":
    unittest.main()
