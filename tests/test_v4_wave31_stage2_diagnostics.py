"""Wave 31A：Sci-Hub L2 跨主机 Referer、验证页分类、BHL 空响应、Stage-2 失败诊断。

Job #3（18 篇）实跑暴露的四个后端根因，这里全部离线复现并钉死：

1. **JS/JSON 转义斜杠**：``sci-hub.vg`` 把下载按钮写成
   ``location.href='https:\\/\\/sci.bban.top\\/pdf\\/...'``。不还原斜杠，
   ``_absolutize`` 会把它拼成 ``https://sci-hub.vg/https:\\/\\/...`` 这种废链接。
2. **跨主机 Referer**：PDF 直链常落在另一个域（``sci.bban.top``），那个域只放行
   "来自镜像落地页"的 Referer；同源或缺 Referer 一律 403。来源站必须从
   ``Candidate`` 一路透传到下载请求，且**只对 L2 生效**。
3. **验证页漏判**：``Verification - Sci-Hub``（英）与
   ``Sci-Hub: проверка на робота``（俄）此前被归成 ``no_pdf``，于是"被拦下"
   伪装成"没有 PDF"。现在必须准确判成 ``captcha`` → ``CAPTCHA_REQUIRED``。
4. **BHL 的 200 + 空正文**：查无此 DOI 的官方答复，不是坏响应。
5. **Stage-2 诊断**：每条 DOI 的脱敏尝试记录挂到条目上 + 顶层 ``failure_breakdown``。

全部 HTTP 只连测试自己起的 ``127.0.0.1`` 服务；跨主机用例是**两个本地端口**
（P1 落地页 → P2 严格校验 Referer 的 PDF 主机），零外网依赖、零 ResourceWarning。
"""

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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

from litman.acquisition import shadow_scihub as shadow  # noqa: E402
from litman.acquisition.builtin_sources.bhl import BhlOAAdapter  # noqa: E402
from litman.acquisition.downloader import DownloadOutcome, StreamDownloader  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    HttpTransport,
    LastResortShadowAdapter,
    SourceChain,
    SourceResult,
    referer_origin,
)
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery import BibRecord, doi_storage  # noqa: E402
from litman.discovery import pdf_grobid  # noqa: E402
from litman.pipeline import PipelineResult, execute_bib_records  # noqa: E402
from litman.pipeline.orchestrator import (  # noqa: E402
    _call_download,
    _new_mirror_state,
    _run_mirrors,
)
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.server.pipeline_manager import (  # noqa: E402
    MAX_ITEM_ATTEMPTS,
    PipelineManager,
    _item_attempts,
)

try:  # 复用 v2.3.1 的本地服务夹具与 PDF 生成器
    from tests.test_v231_openalex_content_and_landing import (
        LocalServer,
        header_of,
        make_pdf,
    )
except ImportError:  # pragma: no cover - 以 tests 为顶层目录运行时
    from test_v231_openalex_content_and_landing import (  # type: ignore  # noqa: E402
        LocalServer,
        header_of,
        make_pdf,
    )

DOI_ALPHA = "10.1234/alpha"
DOI_BETA = "10.1234/beta"
TITLE_ALPHA = "Chromatin assembly pathways in dividing cells"
REQUIRES_PDF = unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")

#: 实测落地页：``onclick`` 里是 JS 转义斜杠，``iframe`` 里是普通绝对地址。
ESCAPED_LANDING = (
    '<html><head><title>10.2307/2112679</title></head><body><ul>'
    '<li><a href="#" onclick="location.href=\'https:\\/\\/sci.bban.top\\/pdf\\/'
    '10.2307\\/2112679.pdf?download=true\'">⇣ save</a></li></ul>'
    '<iframe src="https://sci.bban.top/pdf/10.2307/2112679.pdf#view=FitH"'
    ' id="pdf"></iframe></body></html>')

#: 两份真实验证页（英/俄）与三条常见风控文案。
VERIFICATION_PAGES = {
    "sci-hub.vg": '<html><head><title>Verification - Sci-Hub</title></head>'
                  "<body>Please wait</body></html>",
    "sci-hub.ru": '<html><head><title translate = "ru:title">'
                  "Sci-Hub: проверка на робота</title></head><body></body></html>",
    "ddos-guard": "<html><body>DDoS-Guard checking your connection</body></html>",
    "verify-you-are-human": "<html><body>Verify you are human to continue</body></html>",
    "human-verification": "<html><body>Human verification required</body></html>",
}


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def _landing_html(pdf_url: str) -> str:
    """按实测形态造一页：JS 转义斜杠的 save 按钮 + 普通绝对地址的 iframe。"""
    escaped = pdf_url.replace("/", "\\/")
    return ('<html><body><li><a href="#" onclick="location.href=\'%s?download=true\'">'
            "⇣ save</a></li>"
            '<iframe src="%s#view=FitH" id="pdf"></iframe></body></html>'
            % (escaped, pdf_url))


class _TransportMixin:
    """给需要的用例提供"用完即关"的 transport（避免 keep-alive 桶漏 socket）。"""

    def _transport(self, timeout: float = 5.0):
        transport = HttpTransport(timeout=timeout)
        pool = getattr(transport, "_keepalive", None)
        if pool is not None and hasattr(pool, "close"):
            self.addCleanup(pool.close)
        return transport


class _FailingSource:
    """必定失败的 L1 替身：不发任何请求。"""

    enabled = True

    def __init__(self, name: str, code: str) -> None:
        self.name = name
        self.code = code

    def fetch(self, **kwargs):  # noqa: ARG002
        return SourceResult(self.name, self.code, [], self.code)


class _BytesTransport:
    """``fetch_bytes`` 替身：只回固定的状态/正文，零网络。"""

    mode = "TEST"

    def __init__(self, body: bytes, status: int = 200) -> None:
        self.body = body
        self.status = status
        self.calls: list = []

    def fetch_bytes(self, url, *, headers=None, max_bytes=0):  # noqa: ARG002
        self.calls.append({"url": url, "headers": dict(headers or {})})
        return self.status, {"Content-Type": "application/json"}, self.body


class _StreamResponse:
    """极简 ``open_stream`` 响应：只有 ``status`` / ``read`` / 上下文协议。"""

    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body
        self.headers = {"Content-Type": "application/json"}

    def read(self, _size=None) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _StreamOnlyTransport:
    """只有 ``open_stream`` 的旧式替身（没有 ``fetch_bytes``）。"""

    mode = "TEST"

    def __init__(self, body: bytes, status: int = 200) -> None:
        self.body = body
        self.status = status

    def open_stream(self, url, headers=None):  # noqa: ARG002
        return _StreamResponse(self.status, self.body)


class _StrictRefererHandler(BaseHTTPRequestHandler):
    """**严格校验 Referer** 的 PDF 主机（第二个端口）。

    只有 ``Referer`` 恰好等于镜像落地页的源站时才给 200；其余（同源、缺失、
    乱填）一律 403。这正是 Cloudflare 对 ``sci.bban.top`` 的行为。
    """

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音
        pass

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        cfg = self.server.cfg
        cfg["requests"].append({"path": self.path, "headers": dict(self.headers)})
        if (self.headers.get("Referer") or "") != cfg["expected"]:
            body = b"forbidden"
            self.send_response(403)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = cfg["body"]
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _QuietThreadingServer(ThreadingHTTPServer):
    """关连接时的 ``ConnectionReset`` 是客户端的正常收尾，不该污染测试输出。"""

    daemon_threads = True

    def handle_error(self, request, client_address):  # noqa: ARG002
        import sys as _sys

        exc = _sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class StrictRefererServer:
    """严格校验 Referer 的本地 PDF 主机（期望值可在起好之后回填）。"""

    def __init__(self, body: bytes, expected: str = "") -> None:
        self.server = _QuietThreadingServer(("127.0.0.1", 0), _StrictRefererHandler)
        self.server.cfg = {"expected": expected, "body": body, "requests": []}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base(self) -> str:
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    @property
    def requests(self) -> list:
        return self.server.cfg["requests"]

    def expect(self, referer: str) -> None:
        self.server.cfg["expected"] = referer

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class _NoRefererShadowAdapter(LastResortShadowAdapter):
    """模拟修复前的适配器：候选照旧，但来源站丢失。"""

    def fetch(self, **kwargs):
        result = super().fetch(**kwargs)
        for candidate in result.candidates or ():
            candidate.referer = None
        return result


# --------------------------------------------------------------------------- #
# 1. JS/JSON 转义斜杠
# --------------------------------------------------------------------------- #
class EscapedSlashExtractionTests(unittest.TestCase):
    BASE = "https://sci-hub.vg"

    def test_escaped_slashes_become_a_real_absolute_url(self):
        rows = shadow.extract_pdf_candidates(ESCAPED_LANDING, self.BASE)
        self.assertTrue(rows, "实测落地页里必须能抽出候选")
        self.assertEqual(rows[0], "https://sci.bban.top/pdf/10.2307/2112679.pdf",
                         "iframe 是最高权重来源，且片段 #view=FitH 必须被剥掉")
        # Wave 32A 修正了一条过时断言：这里原先要求 ``?download=true`` 与干净地址
        # **同时**出现在候选里（assertIn）。那条断言把缺陷当成了契约——两个入口
        # 指向同一份 PDF，第一条校验失败后第二条又被下载一遍，白白多烧一次镜像
        # 请求。现在它们按 ``_dedupe_key`` 合并成一条，且留下干净的那条。
        self.assertEqual(rows, ["https://sci.bban.top/pdf/10.2307/2112679.pdf"])
        for url in rows:
            self.assertNotIn("download=true", url,
                             "冗余下载参数必须被合并掉，只留干净地址")

    def test_no_malformed_url_is_ever_produced(self):
        for url in shadow.extract_pdf_candidates(ESCAPED_LANDING, self.BASE):
            self.assertNotIn("\\", url, "转义斜杠必须已还原：%s" % url)
            self.assertFalse(url.startswith(self.BASE + "/http"), url)
            self.assertTrue(url.startswith("https://sci.bban.top/"), url)

    def test_escaped_and_plain_forms_dedupe_to_one_candidate(self):
        html = ('<iframe src="https://sci.bban.top/pdf/x.pdf"></iframe>'
                "<a href=\"#\" onclick=\"location.href='https:\\/\\/sci.bban.top\\/pdf"
                "\\/x.pdf'\">save</a>")
        self.assertEqual(shadow.extract_pdf_candidates(html, self.BASE),
                         ["https://sci.bban.top/pdf/x.pdf"])

    def test_extract_pdf_url_prefers_the_iframe_target(self):
        self.assertEqual(
            shadow.extract_pdf_url(ESCAPED_LANDING, self.BASE),
            "https://sci.bban.top/pdf/10.2307/2112679.pdf")


# --------------------------------------------------------------------------- #
# 2. 验证页分类（准确分类，绝不绕过）
# --------------------------------------------------------------------------- #
class CaptchaClassificationTests(unittest.TestCase):
    def test_real_verification_pages_are_captcha(self):
        for name, page in VERIFICATION_PAGES.items():
            self.assertEqual(shadow.classify_page(page), "captcha", name)

    def test_plain_pages_keep_their_old_verdicts(self):
        self.assertEqual(shadow.classify_page("<html><body>hello</body></html>"), "no_pdf")
        self.assertEqual(
            shadow.classify_page("<html><body>article not found in the database"
                                 "</body></html>"), "not_found")
        self.assertEqual(shadow.classify_page(""), "no_pdf")

    def test_markers_never_imply_bypassing(self):
        """补标记只是"分类更准"，模块里不许出现任何解题/绕过路径。"""
        text = (SOURCE / "src" / "litman" / "acquisition" / "shadow_scihub.py").read_text(
            encoding="utf-8")
        for banned in ("solve_captcha", "bypass", "2captcha", "anticaptcha",
                       "CERT_NONE", "_create_unverified_context"):
            self.assertNotIn(banned, text, banned)


class CaptchaReachesTheAdapterTests(_TransportMixin, unittest.TestCase):
    def _adapter(self, base):
        return LastResortShadowAdapter(enabled=True, transport=self._transport(),
                                       mirrors=[base], sleep=lambda _s: None)

    def test_russian_verification_page_reports_captcha_required(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (
                    200, "text/html", VERIFICATION_PAGES["sci-hub.ru"].encode("utf-8")),
            })
            adapter = self._adapter(server.base)
            result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
        self.assertEqual(result.code, "CAPTCHA_REQUIRED", result.detail)
        self.assertEqual(result.candidates, [])
        self.assertIn("不绕过", result.detail)
        state = [row for row in adapter.pool.snapshot() if row.url == server.base][0]
        self.assertEqual(state.last_kind, "captcha", "镜像必须被记过")
        self.assertGreaterEqual(state.failures, 1)

    def test_english_verification_page_is_not_mistaken_for_no_pdf(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (
                    200, "text/html", VERIFICATION_PAGES["sci-hub.vg"].encode("utf-8")),
            })
            adapter = self._adapter(server.base)
            result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
        self.assertEqual(result.code, "CAPTCHA_REQUIRED", result.detail)
        self.assertNotEqual(result.code, "NO_CANDIDATE")


# --------------------------------------------------------------------------- #
# 3. Candidate.referer 与来源站归一
# --------------------------------------------------------------------------- #
class CandidateRefererTests(unittest.TestCase):
    def test_default_is_none_and_positional_order_is_unchanged(self):
        bare = Candidate("europepmc", "https://e.org/a.pdf")
        self.assertIsNone(bare.referer)
        legacy = Candidate("scihub", "https://m/p.pdf", "10.1/x", "W/\"1\"",
                           "Tue, 01 Jan 2030 00:00:00 GMT", 1024, "l2_mirror")
        self.assertEqual(legacy.doi, "10.1/x")
        self.assertEqual(legacy.etag, "W/\"1\"")
        self.assertEqual(legacy.size_bytes, 1024)
        self.assertEqual(legacy.note, "l2_mirror")
        self.assertIsNone(legacy.referer)

    def test_as_safe_dict_is_byte_identical_without_a_referer(self):
        legacy = Candidate("scihub", "https://m/p.pdf", doi="10.1/x", note="l2_mirror")
        self.assertEqual(legacy.as_safe_dict(), {
            "source": "scihub", "url": "https://m/p.pdf", "doi": "10.1/x",
            "etag": None, "last_modified": None, "size_bytes": None,
            "note": "l2_mirror"})

    def test_as_safe_dict_carries_the_referer_only_when_present(self):
        candidate = Candidate("scihub", "https://sci.bban.top/p.pdf", doi="10.1/x",
                              referer="https://sci-hub.vg/")
        self.assertEqual(candidate.as_safe_dict()["referer"], "https://sci-hub.vg/")

    def test_referer_origin_only_keeps_scheme_host_port(self):
        cases = {
            "https://sci-hub.vg/10.2307/2112679?x=1": "https://sci-hub.vg/",
            "https://sci-hub.vg": "https://sci-hub.vg/",
            "http://127.0.0.1:8123/whatever": "http://127.0.0.1:8123/",
            "http://[::1]:8080/x": "http://[::1]:8080/",
            "HTTPS://Sci-Hub.VG/doi/10.1": "https://sci-hub.vg/",
        }
        for url, expected in cases.items():
            self.assertEqual(referer_origin(url), expected, url)

    def test_referer_origin_rejects_credentials_and_junk(self):
        for url in ("https://user:pw@sci-hub.vg/", "ftp://sci-hub.vg/",
                    "not-a-url", "", None, "javascript:alert(1)"):
            self.assertEqual(referer_origin(url), "", url)


# --------------------------------------------------------------------------- #
# 4. 适配器 / 链：来源站跟着候选走
# --------------------------------------------------------------------------- #
class RefererPassthroughTests(_TransportMixin, unittest.TestCase):
    def _chain(self, base):
        adapter = LastResortShadowAdapter(enabled=True, transport=self._transport(),
                                          mirrors=[base], sleep=lambda _s: None)
        chain = SourceChain([adapter, _FailingSource("openaire", "NO_CANDIDATE")],
                            PortableConfig(enable_shadow_library_fallback=True),
                            sleep=lambda _s: None, min_interval_seconds=0)
        return adapter, chain

    def test_adapter_stamps_the_mirror_origin_on_every_candidate(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html",
                                   _landing_html(server.base + "/pdf/a.pdf").encode()),
            })
            adapter, _chain = self._chain(server.base)
            result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertTrue(result.candidates)
        for candidate in result.candidates:
            self.assertEqual(candidate.referer, server.base + "/")

    def test_chain_rebuild_does_not_drop_the_referer(self):
        """链会把候选重建成自己的对象——重建时必须把 referer 一起搬过去。"""
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html",
                                   _landing_html(server.base + "/pdf/a.pdf").encode()),
            })
            _adapter, chain = self._chain(server.base)
            rows, trail = chain.collect_last_resort_candidates(DOI_ALPHA,
                                                               l1_exhausted=True)
        self.assertEqual({row["source"]: row["code"] for row in trail}["scihub"],
                         "CANDIDATES")
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row.referer, server.base + "/")
            self.assertEqual(row.source, "scihub")


# --------------------------------------------------------------------------- #
# 5. 下载器：L2 用来源站 Referer，L1 一个头都不许变
# --------------------------------------------------------------------------- #
@REQUIRES_PDF
class DownloaderRefererTests(unittest.TestCase):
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
        (self.base / "lib").mkdir(exist_ok=True)
        self.db.register_library("lib-a", "A", str(self.base / "lib"))
        self.job = self.db.create_job("lib-a", "ACQUIRE")
        self.pdf = make_pdf(
            self.base / "p.pdf",
            ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020", TITLE_ALPHA]).read_bytes()

    def _downloader(self):
        downloader = StreamDownloader(TempWorkspace(self.paths, self.config), self.db,
                                      self.config, sleep=lambda _s: None)
        pool = getattr(downloader, "_keepalive", None)
        if pool is not None:
            self.addCleanup(pool.close)
        return downloader

    def _download(self, url, *, source="scihub", referer=None):
        # 每次调用都要一条独立的 job_item（同作业下 doi_key 唯一）。
        self._calls = getattr(self, "_calls", 0) + 1
        item = self.db.add_job_item(self.job, "%s/%d" % (DOI_ALPHA, self._calls), source)
        return self._downloader().download(
            job_id=self.job, item_id=item, library_id="lib-a", doi=DOI_ALPHA,
            url=url, source=source, referer=referer)

    def test_mirror_referer_is_the_only_one_the_pdf_host_accepts(self):
        with StrictRefererServer(self.pdf) as host:
            host.expect("https://sci-hub.vg/")
            ok = self._download(host.base + "/pdf/10.1234/alpha.pdf",
                                referer="https://sci-hub.vg/")
            same_origin = self._download(host.base + "/pdf/10.1234/alpha.pdf")
            bogus = self._download(host.base + "/pdf/10.1234/alpha.pdf",
                                   referer="ftp://evil.example/")
            sent = [header_of(row["headers"], "Referer") for row in host.requests]
        self.assertTrue(ok.ok, ok)
        self.assertEqual(same_origin.code, "FORBIDDEN",
                         "同源 Referer 必须还是 403——否则这条用例证明不了什么")
        self.assertEqual(bogus.code, "FORBIDDEN")
        self.assertEqual(sent, ["https://sci-hub.vg/", host.base + "/", host.base + "/"],
                         "非法 Referer 必须回退同源，而不是照抄")

    def test_l1_source_keeps_its_headers_untouched(self):
        with LocalServer({"/l1.pdf": (200, "application/pdf", self.pdf)}) as server:
            outcome = self._download(server.base + "/l1.pdf", source="europepmc",
                                     referer="https://sci-hub.vg/")
            sent = server.requests[0]["headers"]
        self.assertTrue(outcome.ok, outcome)
        self.assertEqual(header_of(sent, "Referer"), "",
                         "L1 绝不能因为上游传了 referer 就多一个头")
        self.assertNotEqual(header_of(sent, "User-Agent"), shadow.BROWSER_UA)
        self.assertNotIn("Authorization", sent)


# --------------------------------------------------------------------------- #
# 6. 跨主机端到端：P1 落地页 → P2 严格 Referer 的 PDF 主机
# --------------------------------------------------------------------------- #
@REQUIRES_PDF
class CrossHostEndToEndTests(_TransportMixin, unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib-a"
        self.lib.mkdir(parents=True, exist_ok=True)
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))
        patcher = mock.patch.object(pdf_grobid, "is_alive", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = Database(self.paths.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.lib))
        self.pdf = make_pdf(
            self.base / "paper.pdf",
            ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020", TITLE_ALPHA]).read_bytes()

    # -- fixtures ---------------------------------------------------------
    def _record(self):
        return BibRecord(doi=DOI_ALPHA, title=TITLE_ALPHA, first_author_family="Smith",
                         year=2020, confirmation_status="confirmed", tier="A")

    def _chain(self, mirror_base, *, strip_referer=False):
        adapter_cls = _NoRefererShadowAdapter if strip_referer else LastResortShadowAdapter
        adapter = adapter_cls(enabled=True, transport=self._transport(),
                              mirrors=[mirror_base], sleep=lambda _s: None)
        return SourceChain([adapter, _FailingSource("openaire", "NO_CANDIDATE")],
                           PortableConfig(enable_shadow_library_fallback=True),
                           sleep=lambda _s: None, min_interval_seconds=0)

    def _mirror(self, pdf_base):
        """P1：只服务落地页；落地页里的直链指向 P2。"""
        server = LocalServer({})
        landing = _landing_html(pdf_base + "/pdf/10.1234/alpha.pdf")
        server.server.cfg["routes"].update(
            {"/10.1234/alpha": (200, "text/html", landing.encode("utf-8"))})
        return server

    def _run(self, chain, *, parallel=False):
        if parallel:
            chain.allow_prefetch = True
        return execute_bib_records(
            self.db, self.paths, PortableConfig(enable_shadow_library_fallback=True),
            "lib-a", [self._record()], source_chain=chain, allow_network=True)

    def _archived(self):
        return list(self.lib.rglob("*.pdf"))

    # -- cases ------------------------------------------------------------
    def test_sync_path_crosses_hosts_with_the_mirror_referer(self):
        with StrictRefererServer(self.pdf) as host, self._mirror(host.base) as mirror:
            host.expect(mirror.base + "/")
            result = self._run(self._chain(mirror.base))
            sent = [header_of(row["headers"], "Referer") for row in host.requests]
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(sent, [mirror.base + "/"], "只有镜像来源站能过这道门")
        self.assertEqual(len(self._archived()), 1)

    def test_isolated_path_crosses_hosts_with_the_mirror_referer(self):
        """并发隔离路径（工作线程 + ``download_isolated``）同样要带上来源站。"""
        with StrictRefererServer(self.pdf) as host, self._mirror(host.base) as mirror:
            host.expect(mirror.base + "/")
            result = self._run(self._chain(mirror.base), parallel=True)
            sent = [header_of(row["headers"], "Referer") for row in host.requests]
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(sent, [mirror.base + "/"])
        self.assertEqual(len(self._archived()), 1)

    def test_without_the_referer_the_same_run_fails(self):
        """对照组：来源站一丢，同一条链、同一个 PDF 主机立刻 403。"""
        with StrictRefererServer(self.pdf) as host, self._mirror(host.base) as mirror:
            host.expect(mirror.base + "/")
            result = self._run(self._chain(mirror.base, strip_referer=True))
            statuses = [row["path"] for row in host.requests]
        self.assertEqual(result.counts["archived_new"], 0, result.items)
        self.assertEqual(self._archived(), [])
        self.assertTrue(statuses, "对照组必须真的发过请求")
        self.assertEqual(result.items[0]["error_code"], "FORBIDDEN")


# --------------------------------------------------------------------------- #
# 7. 旧替身兼容：不接受 referer / max_attempts 的下载器桩
# --------------------------------------------------------------------------- #
class _StrictSignatureDownloader:
    """只认旧签名的下载器替身：``referer`` 与 ``max_attempts`` 都不接受。"""

    def __init__(self) -> None:
        self.calls: list = []

    def download(self, *, job_id, item_id, library_id, doi, url,
                 source="generic_open_pdf"):  # noqa: ARG002
        self.calls.append({"url": url, "source": source})
        return DownloadOutcome(False, "FORBIDDEN", http_status=403)


class _BoomDownloader:
    """真的坏掉的替身：``TypeError`` 与可选关键字无关，必须原样抛出。"""

    def download(self, **kwargs):  # noqa: ARG002
        raise TypeError("boom inside download")


class LegacyDownloaderCompatTests(unittest.TestCase):
    def _candidate(self):
        return Candidate("scihub", "http://127.0.0.1:9/pdf/a.pdf",
                         doi=DOI_ALPHA, referer="http://127.0.0.1:9/")

    def test_stub_without_referer_or_max_attempts_still_works(self):
        stub = _StrictSignatureDownloader()
        state = _new_mirror_state()
        hit = _run_mirrors([self._candidate()], state=state,
                           record=SimpleNamespace(doi=DOI_ALPHA), item_id=1,
                           downloader=stub, db=None, validator_backend=None,
                           target="A", library_id="lib-a")
        self.assertIsNone(hit)
        self.assertEqual(len(stub.calls), 1, "降级之后必须只成功调用一次")
        self.assertEqual(state["worst"]["code"], "FORBIDDEN")

    def test_real_downloader_receives_the_referer(self):
        seen: list = []

        class _Recording:
            def download(self, **kwargs):
                seen.append(dict(kwargs))
                return DownloadOutcome(False, "FORBIDDEN")

        _run_mirrors([self._candidate()], state=_new_mirror_state(),
                     record=SimpleNamespace(doi=DOI_ALPHA), item_id=1,
                     downloader=_Recording(), db=None, validator_backend=None,
                     target="A", library_id="lib-a")
        self.assertEqual(seen[0]["referer"], "http://127.0.0.1:9/")
        self.assertEqual(seen[0]["max_attempts"], 2, "最后一个候选保留两次机会")

    def test_isolated_stub_without_referer_still_works(self):
        calls: list = []

        def download_fn(*, url, source, max_attempts):  # noqa: ARG001
            calls.append(url)
            return (DownloadOutcome(False, "FORBIDDEN", http_status=403),
                    [{"source": source, "url": url, "http_status": 403,
                      "code": "FORBIDDEN"}])

        sink: list = []
        state = _new_mirror_state()
        hit = _run_mirrors([self._candidate()], state=state,
                           record=SimpleNamespace(doi=DOI_ALPHA), item_id=1,
                           downloader=None, db=None, validator_backend=None,
                           target="A", library_id="lib-a", download_fn=download_fn,
                           attempt_sink=sink)
        self.assertIsNone(hit)
        self.assertEqual(calls, ["http://127.0.0.1:9/pdf/a.pdf"])
        self.assertEqual(sink[0]["code"], "FORBIDDEN")

    def test_a_genuine_type_error_is_not_swallowed(self):
        """``_call_optional`` 只吞"点名可选关键字"的 TypeError，其它照抛。

        （``_run_mirrors`` 本身会把单条候选的异常换成下一条，那是它的职责；
        这里直接钉住降级助手，避免"降级"退化成"吞掉所有 TypeError"。）
        """
        with self.assertRaises(TypeError):
            _call_download(_BoomDownloader(), max_attempts=1, referer="http://m/",
                           job_id=1, item_id=2, library_id="lib-a", doi=DOI_ALPHA,
                           url="http://127.0.0.1:9/a.pdf", source="scihub")


# --------------------------------------------------------------------------- #
# 8. BHL：200 + 空正文是"没收录"，不是"坏响应"
# --------------------------------------------------------------------------- #
class BhlEmptyResponseTests(unittest.TestCase):
    def _adapter(self, transport):
        return BhlOAAdapter(transport, api_key="BHL-TEST-KEY")

    def test_empty_200_is_no_record(self):
        transport = _BytesTransport(b"")
        result = self._adapter(transport).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "NO_OA_CANDIDATE")
        self.assertEqual(result.detail, "BHL 无匹配记录")
        self.assertEqual(result.http_status, 200)
        self.assertEqual(result.candidates, [])
        self.assertTrue(transport.calls, "请求确实发出去了")

    def test_whitespace_only_body_is_the_same(self):
        result = self._adapter(_BytesTransport(b"  \r\n\t ")).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "NO_OA_CANDIDATE")
        self.assertEqual(result.detail, "BHL 无匹配记录")

    def test_non_empty_invalid_json_is_still_invalid(self):
        result = self._adapter(_BytesTransport(b"{not-json")).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "INVALID_RESPONSE")
        self.assertNotEqual(result.code, "NO_OA_CANDIDATE")

    def test_valid_payload_still_yields_candidates(self):
        body = json.dumps({
            "Status": "ok",
            "Result": [{"Url": "https://www.biodiversitylibrary.org/pdf/1.pdf"}],
        }).encode("utf-8")
        result = self._adapter(_BytesTransport(body)).fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertTrue(result.candidates[0].url.startswith("https://"))
        self.assertNotIn("apikey", result.candidates[0].url)
        self.assertNotIn("BHL-TEST-KEY", json.dumps(
            [candidate.as_safe_dict() for candidate in result.candidates]))

    def test_stream_only_transport_gets_the_same_classification(self):
        empty = BhlOAAdapter(_StreamOnlyTransport(b""), api_key="K").fetch(doi=DOI_ALPHA)
        self.assertEqual(empty.code, "NO_OA_CANDIDATE")
        broken = BhlOAAdapter(_StreamOnlyTransport(b"{oops"), api_key="K").fetch(
            doi=DOI_ALPHA)
        self.assertEqual(broken.code, "INVALID_RESPONSE")


# --------------------------------------------------------------------------- #
# 9. Stage-2 诊断：尝试记录挂到条目 + failure_breakdown
# --------------------------------------------------------------------------- #
class _DbCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        (self.base / "lib-a").mkdir(exist_ok=True)
        self.db = Database(self.paths.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.base / "lib-a"))
        self.job = self.db.create_job("lib-a", "pipeline")

    def _raw_attempt(self, item_id, source, payload, status, error_type):
        with self.db.tx():
            self.db._conn.execute(
                "INSERT INTO source_attempts (job_item_id, source, candidate_json,"
                " http_status, error_type, elapsed_ms, attempted_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (item_id, source, payload, status, error_type, None,
                 "2026-01-01T00:00:00Z"))


class ItemAttemptsTests(_DbCase):
    def test_grouped_by_casefolded_doi_with_the_four_documented_fields(self):
        item = self.db.add_job_item(self.job, "10.1234/Alpha", "discovery")
        self.db.record_source_attempt(item, "scihub", "https://sci-hub.vg/10.1234/alpha",
                                      403, "FORBIDDEN")
        self.db.record_source_attempt(item, "openaire", "https://api.openaire.eu/x",
                                      200, "NO_CANDIDATE")
        grouped = _item_attempts(self.db, self.job)
        self.assertEqual(list(grouped), ["10.1234/alpha"], "doi_key 必须小写归一")
        rows = grouped["10.1234/alpha"]
        self.assertEqual([row["source"] for row in rows], ["scihub", "openaire"])
        self.assertEqual(rows[0], {"source": "scihub", "http_status": 403,
                                   "error_type": "FORBIDDEN",
                                   "url": "https://sci-hub.vg/10.1234/alpha"})

    def test_keeps_at_most_twenty_rows_in_ascending_order(self):
        item = self.db.add_job_item(self.job, DOI_ALPHA, "discovery")
        for index in range(MAX_ITEM_ATTEMPTS + 5):
            self.db.record_source_attempt(
                item, "mirror-%02d" % index, "https://m/%d.pdf" % index,
                500, "SERVICE_UNAVAILABLE")
        rows = _item_attempts(self.db, self.job)[DOI_ALPHA]
        self.assertEqual(len(rows), MAX_ITEM_ATTEMPTS)
        self.assertEqual(rows[0]["source"], "mirror-00")
        self.assertEqual(rows[-1]["source"], "mirror-%02d" % (MAX_ITEM_ATTEMPTS - 1))

    def test_url_is_sanitised_and_broken_json_degrades_to_empty(self):
        item = self.db.add_job_item(self.job, DOI_ALPHA, "discovery")
        self._raw_attempt(item, "scihub",
                          json.dumps({"url": "https://m/p.pdf?mailto=a@b.org",
                                      "code": "FORBIDDEN"}), 403, "FORBIDDEN")
        self._raw_attempt(item, "scihub", "{broken", None, "TRANSPORT_ERROR")
        rows = _item_attempts(self.db, self.job)[DOI_ALPHA]
        self.assertEqual(rows[0]["url"], "https://m/p.pdf")
        self.assertEqual(rows[1]["url"], "")

    def test_unknown_job_yields_nothing(self):
        self.assertEqual(_item_attempts(self.db, None), {})
        self.assertEqual(_item_attempts(self.db, 999999), {})


class DiagnosticsSnapshotTests(_DbCase):
    def _settle(self, items, attempts_by_key):
        manager = PipelineManager(self.paths.root)
        result = SimpleNamespace(job_id=self.job, stage="COMPLETED",
                                 counts={"total": len(items)},
                                 items=items, warnings=[], pending_approval_plans=[])
        manager._settle(result, None, {}, None, attempts_by_key)
        return manager.snapshot()

    def test_attempts_are_attached_per_item_and_breakdown_is_aggregated(self):
        item_a = self.db.add_job_item(self.job, "10.1234/alpha", "discovery")
        item_b = self.db.add_job_item(self.job, "10.1234/beta", "discovery")
        self.db.record_source_attempt(item_a, "scihub", "https://m/a.pdf", 403,
                                      "FORBIDDEN")
        self.db.record_source_attempt(item_b, "scihub", "https://m/b.pdf", None,
                                      "CAPTCHA_REQUIRED")
        snapshot = self._settle(
            [{"doi": "10.1234/ALPHA", "error_code": "FORBIDDEN"},
             {"doi": DOI_BETA, "error_code": "CAPTCHA_REQUIRED"},
             {"doi": "10.1234/gamma", "status": "archived_new"}],
            _item_attempts(self.db, self.job))
        by_doi = {item["doi"].casefold(): item for item in snapshot["items"]}
        self.assertEqual(len(by_doi["10.1234/alpha"]["attempts"]), 1)
        self.assertEqual(by_doi["10.1234/alpha"]["attempts"][0]["source"], "scihub")
        self.assertEqual(by_doi["10.1234/gamma"]["attempts"], [],
                         "没有记录时也要有形状恒定的空列表")
        self.assertEqual(snapshot["failure_breakdown"],
                         {"CAPTCHA_REQUIRED": 1, "FORBIDDEN": 1})

    def test_new_fields_are_purely_additive(self):
        snapshot = self._settle([{"doi": DOI_ALPHA}], {})
        self.assertEqual(snapshot["failure_breakdown"], {})
        for key in ("ok", "state", "job_id", "library_id", "allow_network", "progress",
                    "counts", "source_hits", "items", "unresolved_count",
                    "pending_approval_plans", "warnings", "error", "started_at",
                    "finished_at"):
            self.assertIn(key, snapshot, key)

    def test_items_without_error_codes_do_not_pollute_the_breakdown(self):
        snapshot = self._settle(
            [{"doi": DOI_ALPHA, "status": "archived_new", "error_code": None},
             {"doi": DOI_BETA, "status": "failed", "error_code": "FORBIDDEN"}], {})
        self.assertEqual(snapshot["failure_breakdown"], {"FORBIDDEN": 1})


class PipelineManagerWiringTests(unittest.TestCase):
    """``_run`` 必须真的从数据库读回尝试记录（不只是被测的辅助函数对）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        (self.base / "lib-a").mkdir(exist_ok=True)
        self._register_library()

    def _register_library(self):
        # ``_run`` 会自己开关数据库；这里只需要一个已注册的库，先建后关。
        db = Database(self.paths.root)
        try:
            db.register_library("lib-a", "A", str(self.base / "lib-a"))
        finally:
            db.close()

    def test_run_reads_attempts_and_exposes_the_breakdown(self):
        def fake_execute(db, paths, config, library_id, records, **kwargs):  # noqa: ARG001
            job = db.create_job(library_id, "pipeline")
            item = db.add_job_item(job, DOI_ALPHA, "discovery")
            db.record_source_attempt(item, "scihub", "https://sci-hub.vg/x", 403,
                                     "FORBIDDEN")
            return PipelineResult(ok=True, mode="two-stage", stage="COMPLETED",
                                  library_id=library_id, job_id=job,
                                  counts={"total": 1, "failed": 1},
                                  items=[{"doi": DOI_ALPHA, "error_code": "FORBIDDEN",
                                          "detail": "HTTP 403"}])

        manager = PipelineManager(self.paths.root, execute_fn=fake_execute)
        manager._run("lib-a", [{"doi": DOI_ALPHA}], True)
        snapshot = manager.snapshot()
        self.assertEqual(snapshot["state"], "DONE")
        self.assertEqual(snapshot["failure_breakdown"], {"FORBIDDEN": 1})
        self.assertEqual(snapshot["items"][0]["attempts"], [
            {"source": "scihub", "http_status": 403, "error_type": "FORBIDDEN",
             "url": "https://sci-hub.vg/x"}])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
