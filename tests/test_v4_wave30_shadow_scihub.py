"""Wave 30A：Sci-Hub L2 兜底（``shadow_scihub`` + ``LastResortShadowAdapter``）。

全部离线：HTTP 只连测试自己起的 ``127.0.0.1`` 服务；镜像池/限速器的 ``clock`` 与
``sleep`` 都可注入，因此熔断、半开探测、指数冷却的验证零等待。

八组用例对应八条不可协商的边界：

1. 链接提取与打分（六条规则 + 广告/静态资源/验证码/非 http 过滤 + 脱敏）；
2. 页面语义判定（captcha / not_found 英俄双语 / no_pdf）；
3. 镜像池（last_good 优先、硬故障一次熔断、软故障阈值、指数冷却、单飞半开）；
4. 适配器三重门控（开关 / l1_exhausted / transport）与三种结局；
5. 链隔离（``collect_candidates`` 永不碰 L2；``collect_last_resort_candidates`` 拒绝未穷尽）；
6. 端到端 ``execute_bib_records``（同步路径 + 并发隔离路径）；
7. MCP 入口强制 L1-only（用户在 settings.json 开了开关也一样）；
8. TLS 不变量与 ``_vendor/scihub_dl`` 唯一导入点契约。
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from litman.acquisition import shadow_scihub as shadow  # noqa: E402
from litman.acquisition.source_registry import build_source_chain  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    HttpTransport,
    LastResortShadowAdapter,
    SourceChain,
    SourceResult,
    sanitize_url,
)
from litman.db import Database  # noqa: E402
from litman.discovery import BibRecord, doi_storage  # noqa: E402
from litman.discovery import pdf_grobid  # noqa: E402
from litman.pipeline import execute_bib_records  # noqa: E402
from litman.portable import (  # noqa: E402
    LAST_RESORT_SOURCES,
    PortableConfig,
    init_portable_root,
)

try:  # 复用 v2.3.1 的本地服务夹具，避免再造一套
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

LANDING_HTML = (
    "<html><body><div class='ad'><iframe src='https://doubleclick.net/x.pdf'></iframe></div>"
    "<iframe src='/downloads/paper.pdf'></iframe></body></html>")
CAPTCHA_HTML = "<html><body><h1>Please prove you are human</h1></body></html>"
NOT_FOUND_HTML = "<html><body><p>article not found in the database</p></body></html>"


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
class FakeClock:
    """可推进的单调时钟（替代 ``time.monotonic``）。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class _TransportMixin:
    """给需要的用例提供"用完即关"的 transport（避免 keep-alive 桶漏 socket）。"""

    def _transport(self, timeout: float = 5.0):
        transport = HttpTransport(timeout=timeout)
        pool = getattr(transport, "_keepalive", None)
        if pool is not None and hasattr(pool, "close"):
            self.addCleanup(pool.close)
        return transport


class _ForbiddenTransport:
    """一被叫就失败的传输：用来证明"这次根本没发请求"。"""

    mode = "OFFLINE_NULL"

    def __init__(self) -> None:
        self.calls = []

    def fetch_bytes(self, url, **kwargs):  # noqa: ARG002
        self.calls.append(url)
        raise AssertionError("L2 不该在这里发起请求：%s" % url)

    def open_stream(self, url, headers=None):  # noqa: ARG002
        self.calls.append(url)
        raise AssertionError("L2 不该在这里发起请求：%s" % url)


class _FailingSource:
    """必定失败的 L1 替身：不发任何请求。"""

    enabled = True

    def __init__(self, name: str, code: str) -> None:
        self.name = name
        self.code = code

    def fetch(self, **kwargs):  # noqa: ARG002
        return SourceResult(self.name, self.code, [], self.code)


class _FixedSource:
    """给出固定候选的 L1 替身（候选 URL 指向本地假服务）。"""

    enabled = True

    def __init__(self, name: str, url: str) -> None:
        self.name = name
        self.url = url

    def fetch(self, doi="", **kwargs):  # noqa: ARG002
        return SourceResult(self.name, "CANDIDATES",
                            [Candidate(self.name, self.url, doi=doi, note="oa_pdf")])


def _scihub_requests(server) -> list:
    """只看打向镜像的请求（落地页 + 下载直链）。"""
    return [row for row in server.requests
            if row["path"].startswith("/10.1234/") or row["path"].startswith("/downloads/")]


# --------------------------------------------------------------------------- #
# 1. 链接提取与打分
# --------------------------------------------------------------------------- #
class LinkExtractionTests(unittest.TestCase):
    BASE = "https://sci-hub.se"

    def test_iframe_beats_anchor_beats_quoted(self):
        html = (
            "<a href='/downloads/from-anchor.pdf'>a</a>"
            "<iframe src='/downloads/from-iframe.pdf'></iframe>"
            "'https://sci-hub.se/downloads/quoted.pdf'")
        rows = shadow.extract_pdf_candidates(html, self.BASE)
        self.assertEqual(rows[0], "https://sci-hub.se/downloads/from-iframe.pdf")
        self.assertIn("https://sci-hub.se/downloads/from-anchor.pdf", rows)
        self.assertIn("https://sci-hub.se/downloads/quoted.pdf", rows)

    def test_js_location_is_extracted(self):
        html = "<script>document.location = '/downloads/via-js.pdf';</script>"
        self.assertEqual(shadow.extract_pdf_candidates(html, self.BASE),
                         ["https://sci-hub.se/downloads/via-js.pdf"])

    def test_bare_pdf_must_be_absolute(self):
        """裸 ``.pdf`` 只在写全 ``http(s)://`` 时才算候选（相对路径交给 anchor/iframe）。"""
        html = 'body text https://cdn.example.org/a/b.pdf and /paper.pdf'
        rows = shadow.extract_pdf_candidates(html, self.BASE)
        self.assertIn("https://cdn.example.org/a/b.pdf", rows)
        self.assertNotIn("https://sci-hub.se/paper.pdf", rows)
        # 同一个相对路径放进 anchor 才会被收下（规则二）。
        rows = shadow.extract_pdf_candidates("<a href='/paper.pdf'>p</a>" + html, self.BASE)
        self.assertIn("https://sci-hub.se/paper.pdf", rows)

    def test_protocol_relative_url_gets_https(self):
        html = "<iframe src='//sci-hub.se/downloads/pr.pdf'></iframe>"
        self.assertEqual(shadow.extract_pdf_candidates(html, self.BASE),
                         ["https://sci-hub.se/downloads/pr.pdf"])

    def test_ads_static_assets_captcha_and_non_http_are_dropped(self):
        html = (
            "<iframe src='https://doubleclick.net/ad.pdf'></iframe>"
            "<iframe src='https://www.googletagmanager.com/x.pdf'></iframe>"
            "<a href='/style.css'>css</a><a href='/logo.png'>png</a>"
            "<iframe src='/captcha.pdf'></iframe>"
            "<iframe src='/login?next=/downloads/secret.pdf'></iframe>"
            "<a href='javascript:void(0)'>js</a>"
            "<a href='mailto:a@b.c'>mail</a>")
        self.assertEqual(shadow.extract_pdf_candidates(html, self.BASE), [])

    def test_credential_params_are_sanitised(self):
        html = "<iframe src='/downloads/x.pdf?token=SECRET&api_key=K&ok=1'></iframe>"
        rows = shadow.extract_pdf_candidates(html, self.BASE)
        self.assertEqual(len(rows), 1)
        self.assertNotIn("SECRET", rows[0])
        self.assertNotIn("api_key", rows[0])
        self.assertIn("ok=1", rows[0])
        self.assertEqual(rows[0], sanitize_url(rows[0]))

    def test_duplicates_collapse_and_order_is_stable(self):
        html = ("<iframe src='/downloads/x.pdf'></iframe>"
                "<iframe src='/downloads/x.pdf'></iframe>"
                "<a href='/downloads/y.pdf'>y</a>")
        rows = shadow.extract_pdf_candidates(html, self.BASE)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows.count("https://sci-hub.se/downloads/x.pdf"), 1)

    def test_extract_pdf_url_returns_the_first(self):
        html = "<a href='/downloads/z.pdf'>z</a>"
        self.assertEqual(shadow.extract_pdf_url(html, self.BASE),
                         "https://sci-hub.se/downloads/z.pdf")
        self.assertIsNone(shadow.extract_pdf_url("", self.BASE))


# --------------------------------------------------------------------------- #
# 2. 页面语义判定
# --------------------------------------------------------------------------- #
class PageClassificationTests(unittest.TestCase):
    def test_captcha_wins(self):
        for marker in ("captcha", "checking your browser", "just a moment",
                       "cf-challenge", "are you a robot"):
            with self.subTest(marker=marker):
                self.assertEqual(shadow.classify_page("<html>%s</html>" % marker), "captcha")

    def test_not_found_bilingual(self):
        for marker in ("article not found", "not found in the database",
                       "статья не найдена", "не найдена"):
            with self.subTest(marker=marker):
                self.assertEqual(shadow.classify_page("<p>%s</p>" % marker), "not_found")

    def test_no_pdf_and_empty(self):
        self.assertEqual(shadow.classify_page("<html><body>nothing here</body></html>"),
                         "no_pdf")
        self.assertEqual(shadow.classify_page(""), "no_pdf")

    def test_captcha_beats_not_found_when_both_appear(self):
        page = "<html>just a moment ... article not found?</html>"
        self.assertEqual(shadow.classify_page(page), "captcha")


# --------------------------------------------------------------------------- #
# 3. 镜像池：熔断、半开、冷却
# --------------------------------------------------------------------------- #
class MirrorPoolTests(unittest.TestCase):
    MIRRORS = ["https://m1", "https://m2", "https://m3"]

    def _pool(self, **kwargs):
        self.clock = FakeClock()
        kwargs.setdefault("clock", self.clock)
        return shadow.MirrorPool(self.MIRRORS, **kwargs)

    def test_last_good_goes_first(self):
        pool = self._pool()
        pool.mark_ok("https://m3", 0.5)
        self.assertEqual(pool.attempt_order()[0], "https://m3")
        self.assertEqual(pool.last_good(), "https://m3")

    def test_hard_fault_trips_after_a_single_failure(self):
        pool = self._pool(failure_threshold=2)
        pool.mark_mirror_error("https://m1", shadow.ErrorKind.TLS_CERT, "证书过期")
        self.assertFalse(pool.allow("https://m1"))
        self.assertNotIn("https://m1", pool.healthy())
        self.assertTrue(pool.allow("https://m2"))

    def test_soft_fault_needs_the_threshold(self):
        pool = self._pool(failure_threshold=2)
        pool.mark_mirror_error("https://m1", shadow.ErrorKind.HTTP_5XX, "502")
        self.assertTrue(pool.allow("https://m1"), "一次软故障不该熔断")
        pool.mark_mirror_error("https://m1", shadow.ErrorKind.HTTP_5XX, "502")
        self.assertFalse(pool.allow("https://m1"), "达到阈值必须熔断")

    def test_cooldown_grows_exponentially_and_is_capped(self):
        pool = self._pool(base_cooldown=90.0, max_cooldown=600.0)
        pool.mark_mirror_error("https://m1", shadow.ErrorKind.DNS, "nx")
        state = pool.snapshot()[0]
        self.assertAlmostEqual(state.open_until, 90.0, delta=0.01)

        self.clock.advance(90.0)
        self.assertTrue(pool.allow("https://m1"), "冷却到期后应进入半开")
        pool.mark_mirror_error("https://m1", shadow.ErrorKind.DNS, "nx")
        self.assertAlmostEqual(pool.snapshot()[0].open_until, 180.0, delta=0.01)

        for _ in range(6):           # 累计多次后必须停在 600s 上限
            self.clock.advance(pool.snapshot()[0].open_until)
            pool.allow("https://m1")
            pool.mark_mirror_error("https://m1", shadow.ErrorKind.DNS, "nx")
        self.assertAlmostEqual(pool.snapshot()[0].open_until, 600.0, delta=0.01)

    def test_half_open_probe_is_single_flight(self):
        pool = self._pool()
        pool.mark_mirror_error("https://m1", shadow.ErrorKind.CONN_REFUSED, "refused")
        self.clock.advance(90.0)
        self.assertTrue(pool.allow("https://m1"), "第一个线程拿到探测权")
        self.assertFalse(pool.allow("https://m1"), "半开期间只放一个线程")
        pool.mark_ok("https://m1", 0.2)
        self.assertTrue(pool.allow("https://m1"), "成功后必须恢复常态")

    def test_mark_doi_miss_does_not_punish_the_mirror_but_releases_the_gate(self):
        pool = self._pool()
        pool.mark_mirror_error("https://m1", shadow.ErrorKind.TIMEOUT, "慢")
        self.clock.advance(90.0)
        self.assertTrue(pool.allow("https://m1"))
        pool.mark_doi_miss("https://m1", "not_found")
        state = pool.snapshot()[0]
        self.assertEqual(state.failures, 1, "单篇未收录不得计入镜像健康度")
        self.assertFalse(state.half_open)
        self.assertTrue(pool.allow("https://m1"), "闸门必须放掉，否则镜像被永久锁死")

    def test_attempt_order_falls_back_to_earliest_unfreeze(self):
        pool = self._pool()
        for mirror in self.MIRRORS:
            pool.mark_mirror_error(mirror, shadow.ErrorKind.DNS, "nx")
        order = pool.attempt_order()
        self.assertEqual(sorted(order), sorted(self.MIRRORS), "全熔断也要给出探测顺序")


# --------------------------------------------------------------------------- #
# 4. 适配器三重门控
# --------------------------------------------------------------------------- #
class AdapterGatingTests(_TransportMixin, unittest.TestCase):
    def test_disabled_adapter_makes_zero_requests(self):
        transport = _ForbiddenTransport()
        adapter = LastResortShadowAdapter(enabled=False, transport=transport)
        result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
        self.assertEqual(result.code, "SKIPPED_DISABLED")
        self.assertTrue(result.skipped)
        self.assertEqual(result.candidates, [])
        self.assertEqual(transport.calls, [])

    def test_enabled_without_l1_exhaustion_makes_zero_requests(self):
        transport = _ForbiddenTransport()
        adapter = LastResortShadowAdapter(enabled=True, transport=transport)
        result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "NO_CANDIDATE")
        self.assertTrue(result.skipped)
        self.assertEqual(result.candidates, [])
        self.assertEqual(transport.calls, [])
        self.assertIn("L1 exhaustion", result.detail)

    def test_enabled_without_transport_never_opens_a_socket(self):
        adapter = LastResortShadowAdapter(enabled=True)
        result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
        self.assertEqual(result.code, "NO_CANDIDATE")
        self.assertTrue(result.skipped)
        self.assertEqual(result.candidates, [])

    def test_missing_doi_is_a_skip(self):
        adapter = LastResortShadowAdapter(enabled=True, transport=_ForbiddenTransport())
        self.assertEqual(adapter.fetch(doi="  ", l1_exhausted=True).code, "NO_CANDIDATE")

    def test_success_returns_scored_candidates(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
            })
            adapter = self._adapter(server)
            result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertEqual([c.url for c in result.candidates],
                         [server.base + "/downloads/paper.pdf"])
        self.assertEqual(result.candidates[0].source, "scihub")

    def test_mirror_fault_switches_to_the_next_healthy_one(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
            })
            dead = "http://127.0.0.1:1"          # 端口无服务 -> conn_refused 硬故障
            adapter = LastResortShadowAdapter(
                enabled=True, transport=self._transport(3.0), mirrors=[dead, server.base],
                sleep=lambda _s: None)
            result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertEqual([c.url for c in result.candidates],
                         [server.base + "/downloads/paper.pdf"])
        self.assertFalse(adapter.pool.allow(dead), "死镜像必须已熔断")

    def test_not_found_short_circuits_remaining_mirrors(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", NOT_FOUND_HTML.encode("utf-8")),
            })
            adapter = self._adapter(server)
            result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
            hits = len([r for r in server.requests if r["path"] == "/10.1234/alpha"])
        self.assertEqual(result.code, "NOT_FOUND")
        self.assertEqual(hits, 1, "库级未收录不该再轮询其它镜像")

    def test_captcha_is_reported_and_never_bypassed(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", CAPTCHA_HTML.encode("utf-8")),
            })
            adapter = self._adapter(server)
            result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
        self.assertEqual(result.code, "CAPTCHA_REQUIRED")
        self.assertEqual(result.candidates, [])
        self.assertIn("不绕过验证码", result.detail)

    def test_direct_pdf_response_is_a_candidate(self):
        body = b"%PDF-1.7\n" + b"payload-" * 600 + b"\n%%EOF\n"
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "application/pdf", body),
            })
            adapter = self._adapter(server)
            result = adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertEqual([c.url for c in result.candidates],
                         [server.base + "/10.1234/alpha"])

    def test_page_requests_carry_only_browser_headers(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
            })
            with mock.patch.dict(os.environ, {"OPENALEX_API_KEY": "LEAK-1",
                                              "WILEY_TDM_TOKEN": "LEAK-2",
                                              "ELSEVIER_API_KEY": "LEAK-3"}):
                adapter = self._adapter(server)
                adapter.fetch(doi=DOI_ALPHA, l1_exhausted=True)
            page = [r for r in server.requests if r["path"] == "/10.1234/alpha"][0]
        self.assertEqual(header_of(page["headers"], "User-Agent"), shadow.BROWSER_UA)
        self.assertIn("text/html", header_of(page["headers"], "Accept"))
        for name in ("Authorization", "Wiley-TDM-Client-Token", "X-ELS-APIKey",
                     "X-ELS-Insttoken", "Cookie"):
            self.assertEqual(header_of(page["headers"], name), "", name)
        joined = json.dumps(page["headers"])
        for leak in ("LEAK-1", "LEAK-2", "LEAK-3"):
            self.assertNotIn(leak, joined)

    def _adapter(self, server):
        return LastResortShadowAdapter(enabled=True, transport=self._transport(),
                                       mirrors=[server.base], sleep=lambda _s: None)


# --------------------------------------------------------------------------- #
# 5. 链隔离
# --------------------------------------------------------------------------- #
class SourceChainIsolationTests(_TransportMixin, unittest.TestCase):
    def _chain(self, server, *, enabled=True):
        return SourceChain([LastResortShadowAdapter(
            enabled=enabled, transport=self._transport(), mirrors=[server.base],
            sleep=lambda _s: None),
            _FailingSource("broken", "FORBIDDEN")],
            PortableConfig(enable_shadow_library_fallback=enabled),
            sleep=lambda _s: None, min_interval_seconds=0)

    def test_collect_candidates_never_touches_l2_even_when_enabled(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
            })
            chain = self._chain(server, enabled=True)
            candidates, trail = chain.collect_candidates(DOI_ALPHA)
            self.assertEqual(server.requests, [], "L1 聚合阶段一个镜像请求都不能发")
        self.assertEqual(candidates, [])
        codes = {row["source"]: row["code"] for row in trail}
        self.assertEqual(codes["scihub"], "DEFERRED_UNTIL_L1_EXHAUSTED")
        self.assertEqual(codes["broken"], "FORBIDDEN")

    def test_disabled_l2_is_reported_as_skipped(self):
        with LocalServer({}) as server:
            chain = self._chain(server, enabled=False)
            _candidates, trail = chain.collect_candidates(DOI_ALPHA)
            self.assertEqual(server.requests, [])
        self.assertEqual({row["source"]: row["code"] for row in trail}["scihub"],
                         "SKIPPED_DISABLED")

    def test_has_enabled_last_resort_reflects_the_adapter(self):
        with LocalServer({}) as server:
            self.assertTrue(self._chain(server, enabled=True).has_enabled_last_resort)
            self.assertFalse(self._chain(server, enabled=False).has_enabled_last_resort)

    def test_collect_last_resort_refuses_until_l1_is_exhausted(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
            })
            chain = self._chain(server, enabled=True)
            rows, trail = chain.collect_last_resort_candidates(DOI_ALPHA, l1_exhausted=False)
            self.assertEqual(server.requests, [], "未穷尽 L1 时零请求")
        self.assertEqual(rows, [])
        self.assertEqual(trail, [{"source": "scihub", "code": "SKIPPED_L1_NOT_EXHAUSTED"}])

    def test_collect_last_resort_keeps_mirror_scoring_and_sanitises(self):
        html = ("<a href='/downloads/low.pdf'>a</a>"
                "<iframe src='/downloads/high.pdf?token=SECRET'></iframe>")
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", html.encode("utf-8")),
            })
            chain = self._chain(server, enabled=True)
            rows, trail = chain.collect_last_resort_candidates(DOI_ALPHA, l1_exhausted=True)
        self.assertEqual([row.url for row in rows],
                         [server.base + "/downloads/high.pdf",
                          server.base + "/downloads/low.pdf"])
        for row in rows:
            self.assertNotIn("SECRET", row.url)
            self.assertEqual(row.source, "scihub")
        self.assertEqual({row["source"]: row["code"] for row in trail}["scihub"], "CANDIDATES")

    def test_run_reaches_l2_only_after_every_l1_failed(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/beta": (200, "text/html", LANDING_HTML.encode("utf-8")),
            })
            chain = self._chain(server, enabled=True)
            result, trail = chain.run(doi=DOI_BETA, target="A", batch_id="b" * 64,
                                      item_id="i2")
            hits = len([r for r in server.requests if r["path"] == "/10.1234/beta"])
        self.assertTrue(result.ok, trail)
        self.assertEqual(result.source, "scihub")
        self.assertEqual(hits, 1)
        self.assertEqual([row["source"] for row in trail], ["broken", "scihub"])


# --------------------------------------------------------------------------- #
# 6. 端到端：execute_bib_records（同步 + 并发隔离）
# --------------------------------------------------------------------------- #
@REQUIRES_PDF
class EndToEndTests(_TransportMixin, unittest.TestCase):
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

    # -- fixtures ---------------------------------------------------------
    def _record(self, doi=DOI_ALPHA):
        return BibRecord(doi=doi, title=TITLE_ALPHA, first_author_family="Smith",
                         year=2020, confirmation_status="confirmed", tier="A")

    def _pdf(self, name, doi=DOI_ALPHA):
        lines = ["doi:%s" % doi, "Smith Wei", "2020", TITLE_ALPHA]
        return make_pdf(self.base / name, lines).read_bytes()

    def _chain(self, server, l1, *, enabled=True):
        adapters = [LastResortShadowAdapter(
            enabled=enabled, transport=self._transport(), mirrors=[server.base],
            sleep=lambda _s: None), l1]
        chain = SourceChain(adapters,
                            PortableConfig(enable_shadow_library_fallback=enabled),
                            sleep=lambda _s: None, min_interval_seconds=0)
        return chain

    def _config(self, enabled=True):
        return PortableConfig(enable_shadow_library_fallback=enabled)

    def _attempts(self):
        rows = self.db._conn.execute(
            "SELECT source, error_type, candidate_json, http_status FROM source_attempts"
            " ORDER BY id").fetchall()
        return [(row["source"], json.loads(row["candidate_json"]).get("code"),
                 row["http_status"]) for row in rows]

    def _run(self, server, chain, *, config=None, allow_prefetch=False):
        if allow_prefetch:
            chain.allow_prefetch = True
        return execute_bib_records(self.db, self.paths, config or self._config(True),
                                   "lib-a", [self._record()],
                                   source_chain=chain, allow_network=True)

    # -- 开关关 ----------------------------------------------------------
    def test_switch_off_makes_zero_scihub_requests(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
                "/downloads/paper.pdf": (200, "application/pdf", self._pdf("ok.pdf")),
            })
            chain = self._chain(server, _FailingSource("broken", "FORBIDDEN"),
                                enabled=False)
            result = self._run(server, chain, config=self._config(False))
            hits = _scihub_requests(server)
        self.assertEqual(result.counts["archived_new"], 0)
        self.assertEqual(hits, [], "开关关着时 L2 绝不能发请求")
        self.assertEqual(self._attempts(), [],
                         "开关关着时不得额外多写任何 source_attempts 行")

    # -- L1 命中 ---------------------------------------------------------
    def test_l1_success_never_reaches_l2(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
                "/l1.pdf": (200, "application/pdf", self._pdf("l1.pdf")),
            })
            chain = self._chain(server, _FixedSource("europepmc",
                                                     server.base + "/l1.pdf"))
            result = self._run(server, chain)
            hits = _scihub_requests(server)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(hits, [], "L1 成功时必须一次都不碰 L2")
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 1)

    # -- L1 403 -> L2 ----------------------------------------------------
    def test_l1_forbidden_then_l2_archives_with_browser_headers(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/l1.pdf": (403, "text/plain", b""),
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
                "/downloads/paper.pdf": (200, "application/pdf", self._pdf("ok.pdf")),
            })
            chain = self._chain(server, _FixedSource("wiley_tdm",
                                                     server.base + "/l1.pdf"))
            env = {"OPENALEX_API_KEY": "LEAK-OPENALEX", "WILEY_TDM_TOKEN": "LEAK-WILEY",
                   "ELSEVIER_API_KEY": "LEAK-ELSEVIER"}
            with mock.patch.dict(os.environ, env):
                result = self._run(server, chain)
            downloads = [r for r in server.requests
                         if r["path"] == "/downloads/paper.pdf"]
            l1 = [r for r in server.requests if r["path"] == "/l1.pdf"]

        self.assertEqual(result.counts["archived_new"], 1, result.items)
        attempts = self._attempts()
        self.assertEqual(attempts[0][:2], ("wiley_tdm", "FORBIDDEN"),
                         "L1 的 403 必须先留痕")
        self.assertIn("scihub", [row[0] for row in attempts])
        self.assertEqual(len(downloads), 1)
        headers = downloads[0]["headers"]
        self.assertEqual(header_of(headers, "User-Agent"), shadow.BROWSER_UA)
        self.assertEqual(header_of(headers, "Referer"), server.base + "/")
        for name in ("Authorization", "Wiley-TDM-Client-Token", "X-ELS-APIKey",
                     "X-ELS-Insttoken"):
            self.assertEqual(header_of(headers, name), "", name)
        joined = json.dumps(headers)
        for leak in env.values():
            self.assertNotIn(leak, joined)
        # L1 的请求头仍是 litman 自己的 UA（不被 L2 的浏览器 UA 污染）
        self.assertNotEqual(header_of(l1[0]["headers"], "User-Agent"), shadow.BROWSER_UA)
        self.assertEqual(header_of(l1[0]["headers"], "Referer"), "")

    # -- L1 0 候选 -> L2 --------------------------------------------------
    def test_l1_no_candidate_then_l2_archives(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
                "/downloads/paper.pdf": (200, "application/pdf", self._pdf("ok.pdf")),
            })
            chain = self._chain(server, _FailingSource("openaire", "NO_CANDIDATE"))
            result = self._run(server, chain)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        attempts = self._attempts()
        self.assertEqual(attempts[0][:2], ("openaire", "NO_CANDIDATE"),
                         "L1 查源失败必须先于 L2 留痕")
        self.assertEqual(attempts[-1][0], "scihub")

    # -- 假/错文献 PDF ----------------------------------------------------
    def test_wrong_pdf_is_rejected_by_double_validation(self):
        wrong = self._pdf("wrong.pdf", doi="10.9999/not-alpha")
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
                "/downloads/paper.pdf": (200, "application/pdf", wrong),
            })
            chain = self._chain(server, _FailingSource("openaire", "NO_CANDIDATE"))
            result = self._run(server, chain)
        self.assertEqual(result.counts["archived_new"], 0, result.items)
        self.assertEqual(list(self.lib.rglob("*.pdf")), [],
                         "身份不符的 PDF 绝不能进库")
        self.assertNotEqual(result.items[0].get("error_code"), None)

    # -- 验证码 -----------------------------------------------------------
    def test_captcha_fails_cleanly_with_the_actionable_code(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", CAPTCHA_HTML.encode("utf-8")),
            })
            chain = self._chain(server, _FailingSource("openaire", "NO_CANDIDATE"))
            result = self._run(server, chain)
        self.assertEqual(result.counts["failed"], 1)
        self.assertEqual(result.counts["archived_new"], 0)
        self.assertEqual(result.items[0]["error_code"], "CAPTCHA_REQUIRED")
        self.assertEqual(len([row for row in self._attempts()
                              if row[0] == "scihub" and row[1] == "CAPTCHA_REQUIRED"]), 1)

    # -- 并发隔离路径 -----------------------------------------------------
    def test_isolated_path_also_records_l1_then_l2(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/l1.pdf": (403, "text/plain", b""),
                "/10.1234/alpha": (200, "text/html", LANDING_HTML.encode("utf-8")),
                "/downloads/paper.pdf": (200, "application/pdf", self._pdf("ok.pdf")),
            })
            chain = self._chain(server, _FixedSource("wiley_tdm",
                                                     server.base + "/l1.pdf"))
            result = self._run(server, chain, allow_prefetch=True)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        attempts = self._attempts()
        self.assertEqual(attempts[0][:2], ("wiley_tdm", "FORBIDDEN"))
        self.assertIn("scihub", [row[0] for row in attempts])

    def test_isolated_path_captcha_is_recorded(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", CAPTCHA_HTML.encode("utf-8")),
            })
            chain = self._chain(server, _FailingSource("openaire", "NO_CANDIDATE"))
            result = self._run(server, chain, allow_prefetch=True)
        self.assertEqual(result.items[0]["error_code"], "CAPTCHA_REQUIRED")
        self.assertTrue([row for row in self._attempts()
                         if row[0] == "scihub" and row[1] == "CAPTCHA_REQUIRED"])


# --------------------------------------------------------------------------- #
# 7. MCP 强制 L1-only
# --------------------------------------------------------------------------- #
class McpForcesL1OnlyTests(unittest.TestCase):
    def test_l1_only_config_forces_the_switch_and_drops_the_name(self):
        from litman.mcp.tools import _l1_only_config

        user = PortableConfig(enable_shadow_library_fallback=True,
                              enabled_custom_sources=["scihub", "my_plugin"])
        pinned = _l1_only_config(user)
        self.assertFalse(pinned.enable_shadow_library_fallback)
        self.assertEqual(pinned.enabled_custom_sources, ["my_plugin"])
        self.assertTrue(user.enable_shadow_library_fallback, "用户配置本身不得被改动")

    def test_mcp_tool_hands_a_pinned_config_to_the_runner(self):
        """MCP 入口必须把 settings.json 里的开关压回 False 再执行。

        离线手法：把 ``execute_bib_records`` 换成记录参数的替身——真实调用会走
        默认链打真实外网，那在测试里既慢又不该发生。
        """
        from types import SimpleNamespace
        from unittest import mock as _mock

        from litman.mcp import tools as mcp_tools
        from litman.portable import save_config

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        paths = init_portable_root(base / "portable")
        library = base / "lib-a"
        library.mkdir(parents=True, exist_ok=True)
        save_config(paths, PortableConfig(enable_shadow_library_fallback=True))

        db = Database(paths.root)
        self.addCleanup(db.close)
        db.register_library("lib-a", "A", str(library))
        db.upsert_work(doi=DOI_ALPHA, title=TITLE_ALPHA,
                       first_author_family="Smith", year=2020)
        db.close()

        captured = {}

        def fake_execute(database, paths_arg, config, library_id, records, **kwargs):  # noqa: ARG001
            captured["config"] = config
            captured["records"] = list(records)
            return SimpleNamespace(ok=True, job_id=None, counts={"archived_new": 0},
                                   items=[], warnings=[])

        ctx = mcp_tools.ToolContext(portable_root=paths.root,
                                    config=PortableConfig(enable_shadow_library_fallback=True))
        with _mock.patch("litman.pipeline.execute_bib_records", side_effect=fake_execute):
            payload = mcp_tools.run_oa_download(
                ctx, {"library_id": "lib-a", "dois": [DOI_ALPHA]})

        self.assertTrue(payload["ok"], payload)
        self.assertEqual(len(captured["records"]), 1, "DOI 必须解析成一条记录")
        pinned = captured["config"]
        self.assertFalse(pinned.enable_shadow_library_fallback,
                         "MCP 自动化入口绝不能调用 Sci-Hub")
        self.assertFalse(build_source_chain(None, pinned).has_enabled_last_resort,
                         "压回开关后装配出的链不该有可用的 L2 适配器")
        # 对照：磁盘上的用户配置仍然是他自己打开的（MCP 只改自己那份克隆）。
        from litman.portable import load_config as _load

        self.assertTrue(_load(paths).enable_shadow_library_fallback)


# --------------------------------------------------------------------------- #
# 8. TLS 不变量与 vendor 契约
# --------------------------------------------------------------------------- #
class TlsAndVendorContractTests(unittest.TestCase):
    def test_shadow_module_never_weakens_tls(self):
        text = (SOURCE / "src" / "litman" / "acquisition" / "shadow_scihub.py").read_text(
            encoding="utf-8")
        self.assertNotIn("CERT_NONE", text)
        self.assertNotIn("_create_unverified_context", text)
        self.assertNotIn("check_hostname", text)

    def test_only_intake_imports_the_vendored_downloader(self):
        importers = sorted(
            path.relative_to(SOURCE / "src").as_posix()
            for path in (SOURCE / "src").rglob("*.py")
            if "import scihub_dl" in path.read_text(encoding="utf-8", errors="replace")
            and "_vendor" not in str(path))
        self.assertEqual(importers, ["litman/intake/doi.py"])

    def test_tls_cert_failure_is_classified_as_a_hard_fault(self):
        import ssl

        exc = ssl.SSLCertVerificationError("expired")
        self.assertEqual(shadow.classify_error(exc), shadow.ErrorKind.TLS_CERT)
        self.assertIn(shadow.ErrorKind.TLS_CERT, shadow.HARD_FAULT_KINDS)

    def test_classify_error_covers_the_documented_kinds(self):
        import socket
        import urllib.error

        cases = [
            (socket.gaierror("nx"), shadow.ErrorKind.DNS),
            (socket.timeout("t"), shadow.ErrorKind.TIMEOUT),
            (ConnectionRefusedError(), shadow.ErrorKind.CONN_REFUSED),
            (ConnectionResetError(), shadow.ErrorKind.CONN_RESET),
            (urllib.error.HTTPError("u", 403, "forbidden", {}, None),
             shadow.ErrorKind.HTTP_4XX),
            (urllib.error.HTTPError("u", 503, "busy", {}, None),
             shadow.ErrorKind.HTTP_5XX),
            (ValueError("bad"), shadow.ErrorKind.BAD_URL),
            (RuntimeError("?"), shadow.ErrorKind.OTHER),
        ]
        for exc, expected in cases:
            with self.subTest(exc=type(exc).__name__):
                self.assertEqual(shadow.classify_error(exc), expected)

    def test_env_mirrors_are_validated_and_deduplicated(self):
        env = {"SCIHUB_MIRRORS": ("https://a.example/, ftp://bad.example, "
                                  "http://user:pw@b.example, , https://a.example,"
                                  "https://c.example/path/")}
        self.assertEqual(shadow.mirrors_from_env(env),
                         ["https://a.example", "https://c.example/path"])

    def test_env_mirrors_fall_back_to_defaults(self):
        self.assertEqual(shadow.mirrors_from_env({"SCIHUB_MIRRORS": "ftp://x, "}),
                         list(shadow.DEFAULT_MIRRORS))
        self.assertEqual(len(shadow.DEFAULT_MIRRORS), 11)
        self.assertEqual(shadow.mirrors_from_env({}), list(shadow.DEFAULT_MIRRORS))

    def test_registry_wires_mirrors_and_transport_but_keeps_it_disabled(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        paths = init_portable_root(Path(tmp.name) / "portable")
        chain = build_source_chain(paths, PortableConfig())
        adapter = chain.order[-1]
        # Wave 39A：L2 变成三个源，链尾不再固定是 scihub；这里钉的契约是
        # "链尾恒为某个 L2 源、且默认关闭"。scihub 自己的接线在下面单独校验。
        self.assertIn(adapter.name, LAST_RESORT_SOURCES)
        self.assertFalse(adapter.enabled)
        self.assertIsNotNone(adapter.transport)
        self.assertFalse(chain.has_enabled_last_resort)
        enabled = build_source_chain(paths, PortableConfig(enable_shadow_library_fallback=True))
        self.assertTrue(enabled.has_enabled_last_resort)
        self.assertIn(enabled.order[-1].name, LAST_RESORT_SOURCES, "L2 恒排链尾")
        sci = next(a for a in enabled.order if a.name == "scihub")
        self.assertTrue(sci.enabled, "scihub 也必须被同一次开关打开")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
