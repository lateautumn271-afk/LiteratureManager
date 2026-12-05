"""V2.6-T1：Keep-Alive 连接池 / 无标题书目定位 / 节标题截断 / ACS-MDPI / PMC 镜像。

七组覆盖：

1. ``litman.keepalive``：真实 ``127.0.0.1`` 服务上的连接复用、旧连接断连自愈、
   ``Connection: close`` 不回池、跨主机重定向剥离 ``Authorization``；
2. ``ApiClient``：缓存键不含 mailto、替换 opener 后完全走旧路径、搜索超时放宽到 10s；
3. 无标题条目的四项硬匹配（作者/年份/卷页/刊名），缺任一项必须拒绝；
4. 期刊缩写匹配（Nat. Geosci. / PNAS / EMBO J. / N. Engl. J. Med. / Annu. Rev.）；
5. ``NEXT_SECTION_RE`` 能截断独立成行的节标题；
6. ACS / MDPI 分号作者体例与 Science 无标题体例；
7. Europe PMC ``/articles/pmcXXXX`` 补 PMC 镜像候选。

全部离线：HTTP 只连测试自己起的 ``127.0.0.1`` 服务。
"""

import io
import json
import os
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

from litman.acquisition import sources as sources_mod  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    HttpTransport,
    normalize_candidate_urls,
)
from litman.discovery import DOFE_v6 as dofe  # noqa: E402
from litman.discovery import pdf_refs  # noqa: E402
from litman.keepalive import KeepAliveError, KeepAlivePool  # noqa: E402
from litman.pipeline import orchestrator  # noqa: E402


# --------------------------------------------------------------------------- #
# 本地 Keep-Alive 服务
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):        # 静音
        pass

    def do_GET(self):                     # noqa: N802 - http.server 约定
        cfg = self.server.cfg
        cfg["ports"].append(self.client_address[1])
        cfg["auth"].append(self.headers.get("Authorization", ""))
        cfg["paths"].append(self.path)
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", cfg["target"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"ok": True, "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if self.path.startswith("/close"):
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        if self.path.startswith("/drop"):
            # 故意不声明 close，然后直接关掉连接：模拟服务端静默回收空闲连接
            self.close_connection = True


class _Server:
    def __init__(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.cfg = {"ports": [], "auth": [], "paths": [], "target": ""}
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


class KeepAlivePoolTests(unittest.TestCase):
    def test_second_request_reuses_the_same_tcp_connection(self):
        with _Server() as server:
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            first = pool.request(server.base + "/json")
            second = pool.request(server.base + "/json")
        self.assertEqual(first[0], 200)
        self.assertEqual(second[0], 200)
        self.assertEqual(len(server.httpd.cfg["ports"]), 2)
        self.assertEqual(server.httpd.cfg["ports"][0], server.httpd.cfg["ports"][1],
                         "同一连接必须复用（端口相同）")

    def test_stale_idle_connection_heals_transparently(self):
        with _Server() as server:
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            self.assertEqual(pool.request(server.base + "/drop")[0], 200)
            # 服务端已经把这条连接悄悄关掉；下一次请求必须自愈而不是抛异常
            status, _headers, body = pool.request(server.base + "/json")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertNotEqual(server.httpd.cfg["ports"][0], server.httpd.cfg["ports"][1],
                            "旧连接已断，必须新建一条")

    def test_connection_close_is_not_pooled(self):
        with _Server() as server:
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            self.assertEqual(pool.request(server.base + "/close")[0], 200)
            self.assertEqual(pool.request(server.base + "/json")[0], 200)
        self.assertNotEqual(server.httpd.cfg["ports"][0], server.httpd.cfg["ports"][1])

    def test_redirect_across_hosts_drops_authorization(self):
        with _Server() as server, _Server() as other:
            server.httpd.cfg["target"] = other.base.replace("127.0.0.1", "localhost") + "/json"
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            status, _headers, _body = pool.request(
                server.base + "/redirect", headers={"Authorization": "Bearer SECRET"})
            self.assertEqual(status, 200)
            self.assertEqual(other.httpd.cfg["auth"][-1], "", "跨主机重定向必须剥掉凭据")
            self.assertEqual(server.httpd.cfg["auth"][0], "Bearer SECRET",
                             "同主机第一跳仍要带凭据")

    def test_default_tls_verification_is_kept(self):
        """池只用 ssl.create_default_context()，绝不 unverified。"""
        import inspect

        from litman import keepalive

        source = inspect.getsource(keepalive)
        self.assertIn("ssl.create_default_context()", source)
        self.assertNotIn("_create_unverified_context", source)
        self.assertNotIn("CERT_NONE", source)

    def test_bad_proxy_scheme_is_rejected(self):
        with self.assertRaises(ValueError):
            KeepAlivePool(proxy_url="socks5://127.0.0.1:1080")

    def test_close_is_idempotent(self):
        pool = KeepAlivePool()
        pool.close()
        pool.close()


# --------------------------------------------------------------------------- #
# ApiClient 接入
# --------------------------------------------------------------------------- #
class ApiClientKeepAliveTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name) / "cache.json"

    def _client(self, email="", timeout=12.0):
        return dofe.ApiClient(email, 0.0, timeout, self.cache)

    def test_search_timeout_is_relaxed_to_ten_seconds(self):
        self.assertEqual(self._client(timeout=12.0).search_timeout, 10.0)
        self.assertEqual(self._client(timeout=4.0).search_timeout, 4.0)

    def test_cache_key_never_contains_mailto(self):
        client = self._client(email="secret@example.org")
        with mock.patch.object(client, "_keepalive_json", return_value={"ok": 1}):
            client.get("https://api.crossref.org/works",
                       {"query": "x", "mailto": "secret@example.org"})
            client.save()
        raw = self.cache.read_text(encoding="utf-8")
        self.assertNotIn("secret@example.org", raw, "邮箱绝不能落进缓存文件")
        self.assertNotIn("mailto", raw)

    def test_replaced_opener_bypasses_the_pool(self):
        client = self._client()
        response = mock.MagicMock()
        response.__enter__.return_value = io.StringIO(json.dumps({"ok": 2}))
        client.opener = mock.Mock()
        client.opener.open.return_value = response
        with mock.patch.object(client._keepalive, "request",
                               side_effect=AssertionError("不该走连接池")):
            data = client.get("https://api.crossref.org/works", {"query": "y"})
        self.assertEqual(data, {"ok": 2})
        self.assertTrue(client.opener.open.called)

    def test_default_opener_goes_through_the_pool(self):
        client = self._client()
        with mock.patch.object(client._keepalive, "request",
                               return_value=(200, {}, b'{"ok": 3}')) as fake:
            data = client.get("https://api.openalex.org/works", {"filter": "x"})
        self.assertEqual(data, {"ok": 3})
        self.assertTrue(fake.called)
        url = fake.call_args[0][0]
        self.assertIn("api.openalex.org", url)

    def test_non_2xx_becomes_http_error_for_existing_retry_logic(self):
        client = self._client()
        with mock.patch.object(client._keepalive, "request",
                               return_value=(429, {"retry-after": "0"}, b"{}")):
            with self.assertRaises(RuntimeError):
                client.get("https://api.crossref.org/works", {"query": "z"}, attempts=1)


# --------------------------------------------------------------------------- #
# 无标题书目定位
# --------------------------------------------------------------------------- #
def _no_title_ref():
    return dofe.make_reference("1", "G. Hodgson, Mar. Pollut. Bull. 38, 345 (1999).")


def _candidate(**over):
    base = dict(doi="10.1016/s0025-326x(98)00163-2", title="A paper about pollution",
                year=1999, years=[1999], authors=["Hodgson G"], source="Crossref",
                kind="journal-article", venue="Marine Pollution Bulletin",
                short_venue="Mar. Pollut. Bull.", volume="38", issue="", page="345")
    base.update(over)
    return base


class _LocatorClient:
    """只实现书目定位两个方法的替身客户端（不联网）。"""

    def __init__(self, crossref=(), europepmc=()):
        self._crossref = list(crossref)
        self._europepmc = list(europepmc)
        self.calls = []
        self.source_flags = {}

    def crossref_bibliographic_locator(self, ref):
        self.calls.append("crossref")
        return list(self._crossref)

    def europepmc_bibliographic_locator(self, ref):
        self.calls.append("europepmc")
        return list(self._europepmc)


class BibliographicResolutionTests(unittest.TestCase):
    def test_reference_is_parsed_as_title_less_with_full_locator(self):
        ref = _no_title_ref()
        self.assertEqual(ref.title, "")
        self.assertEqual(ref.journal, "Mar. Pollut. Bull.")
        self.assertEqual(ref.author, "G. Hodgson")
        self.assertEqual((ref.year, ref.volume, ref.pages), (1999, "38", "345"))
        self.assertTrue(dofe.has_bib_locator(ref))

    def test_four_hard_evidences_confirm(self):
        ref = _no_title_ref()
        result = dofe.resolve(ref, _LocatorClient(crossref=[_candidate()]))
        self.assertEqual(result.status, "已确认", result.comment)
        self.assertEqual(result.doi, "10.1016/s0025-326x(98)00163-2")
        self.assertEqual(result.comment, "书目坐标（作者、期刊、卷页、年份）四项硬匹配")
        self.assertEqual(result.title, "A paper about pollution")

    def test_missing_volume_or_page_is_rejected(self):
        ref = _no_title_ref()
        for broken in (_candidate(volume=""), _candidate(page="")):
            with self.subTest(volume=broken["volume"], page=broken["page"]):
                result = dofe.resolve(ref, _LocatorClient(crossref=[broken]))
                self.assertNotEqual(result.status, "已确认")

    def test_year_gap_over_one_is_rejected(self):
        ref = _no_title_ref()
        result = dofe.resolve(ref, _LocatorClient(crossref=[_candidate(year=1995, years=[1995])]))
        self.assertNotEqual(result.status, "已确认")

    def test_wrong_journal_is_rejected(self):
        ref = _no_title_ref()
        result = dofe.resolve(ref, _LocatorClient(
            crossref=[_candidate(venue="Science", short_venue="Science")]))
        self.assertNotEqual(result.status, "已确认")

    def test_author_mismatch_is_rejected(self):
        ref = _no_title_ref()
        result = dofe.resolve(ref, _LocatorClient(crossref=[_candidate(authors=["Someone Else"])]))
        self.assertNotEqual(result.status, "已确认")

    def test_llm_verified_false_can_never_confirm(self):
        ref = _no_title_ref()
        result = dofe.resolve(ref, _LocatorClient(crossref=[_candidate(verified=False)]))
        self.assertNotEqual(result.status, "已确认")

    def test_europepmc_locator_is_used_as_second_source(self):
        ref = _no_title_ref()
        client = _LocatorClient(europepmc=[dict(_candidate(
            doi="10.9999/pmc", source="Europe PMC", venue="Marine Pollution Bulletin",
            short_venue="Marine Pollution Bulletin"))])
        result = dofe.resolve(ref, client)
        self.assertEqual(result.status, "已确认", result.comment)
        self.assertIn("europepmc", client.calls)

    def test_without_locator_still_reports_missing_title(self):
        ref = dofe.Reference("1", "Some scrambled text", "", "", None, [])
        result = dofe.resolve(ref, _LocatorClient())
        self.assertEqual(result.status, "待核查")
        self.assertIn("缺少可识别的标题", result.comment)


class JournalMatchTests(unittest.TestCase):
    CASES = [
        ("Nat. Geosci.", "Nature Geoscience"),
        ("Annu. Rev. Ecol. Evol. Syst.", "Annual Review of Ecology, Evolution, and Systematics"),
        ("Proc. Natl. Acad. Sci. U.S.A.", "Proceedings of the National Academy of Sciences"),
        ("EMBO J.", "The EMBO Journal"),
        ("N. Engl. J. Med.", "New England Journal of Medicine"),
        ("Science", "Science"),
    ]

    def test_abbreviations_match_full_titles(self):
        for short, full in self.CASES:
            with self.subTest(short=short):
                self.assertTrue(dofe.journal_matches(short, {"venue": full}))
                self.assertTrue(dofe.journal_matches(full, {"short_venue": short}))

    def test_different_journals_do_not_match(self):
        for left, right in (("Nature", "Science"), ("Cell", "Ecology Letters")):
            with self.subTest(left=left, right=right):
                self.assertFalse(dofe.journal_matches(left, {"venue": right}))

    def test_titled_references_keep_the_old_confirmation_path(self):
        ref = dofe.make_reference(
            "1", "Hodgson G. A paper about pollution. Mar. Pollut. Bull. 1999; 38: 345-350.")
        candidate = _candidate(page="345-350")
        self.assertTrue(ref.title, "有标题的条目仍然解析出标题")
        rated = dofe.assess(ref, candidate)
        self.assertIn("title_score", rated)
        self.assertGreater(rated["title_score"], 0.5)
        self.assertNotIn("match_note", rated, "有标题路径完全不走书目坐标分支")


# --------------------------------------------------------------------------- #
# pdf_grobid：期刊名不再被当成题名
# --------------------------------------------------------------------------- #
class GrobidJournalNotTitleTests(unittest.TestCase):
    XML = """<biblStruct xmlns="http://www.tei-c.org/ns/1.0">
      <monogr>
        <title level="j">Marine Pollution Bulletin</title>
        <author><persName><surname>Hodgson</surname><forename>G</forename></persName></author>
        <imprint><biblScope unit="volume">38</biblScope>
                 <biblScope unit="page" from="345" to="345"/><date when="1999"/></imprint>
      </monogr>
    </biblStruct>"""

    def test_level_j_never_becomes_the_title(self):
        import xml.etree.ElementTree as ET

        ref = dofe and __import__("litman.discovery.pdf_grobid", fromlist=["x"])
        parsed = ref._bibl_to_ref(ET.fromstring(self.XML))
        self.assertEqual(parsed["title"], "", "期刊名绝不能当题名")
        self.assertEqual(parsed["journal"], "Marine Pollution Bulletin")
        self.assertEqual(parsed["authors"], ["Hodgson G"])
        self.assertEqual(parsed["volume"], "38")
        self.assertEqual(parsed["pages"], "345")


# --------------------------------------------------------------------------- #
# 节标题截断 / ACS-MDPI / PMC 镜像
# --------------------------------------------------------------------------- #
class NextSectionRegexTests(unittest.TestCase):
    def test_standalone_headings_are_recognised(self):
        for line in ("ACKNOWLEDGMENTS", "ACKNOWLEDGEMENTS", "Appendix",
                     "Appendix A: Proofs", "Supporting Online Material",
                     "Notes and Acknowledgments", "Received on March 3, 2019"):
            with self.subTest(line=line):
                self.assertIsNotNone(pdf_refs.NEXT_SECTION_RE.match(line))

    def test_reference_lines_are_not_headings(self):
        for line in ("Abbott JR, Bell K. Alpha assembly of chromatin. J Test Biol 2019; 12: 101.",
                     "References"):
            with self.subTest(line=line):
                self.assertIsNone(pdf_refs.NEXT_SECTION_RE.match(line))


class AcsMdpiParsingTests(unittest.TestCase):
    def test_mdpi_semicolon_authors_with_title(self):
        ref = dofe.make_reference(
            "1", "Aryan, P.; Sampath, S.; Sohn, H. An overview of recent sensor "
                 "developments. Sensors 2018, 18, 1981.")
        self.assertEqual(ref.author, "Aryan, P.; Sampath, S.; Sohn, H.")
        self.assertEqual(ref.title, "An overview of recent sensor developments")
        self.assertEqual(ref.journal, "Sensors")
        self.assertEqual((ref.year, ref.volume, ref.pages), (2018, "18", "1981"))

    def test_acs_title_less_entry(self):
        ref = dofe.make_reference("1", "Murray, B. E. N. Engl. J. Med. 2000, 342, 710.")
        self.assertEqual(ref.title, "")
        self.assertEqual(ref.author, "Murray, B. E.")
        self.assertEqual(ref.journal, "N. Engl. J. Med.")
        self.assertEqual((ref.year, ref.volume, ref.pages), (2000, "342", "710"))
        self.assertTrue(dofe.has_bib_locator(ref))

    def test_science_title_less_entry(self):
        ref = _no_title_ref()
        self.assertEqual(ref.journal, "Mar. Pollut. Bull.")
        self.assertEqual(ref.pages, "345")


class EuropePmcMirrorTests(unittest.TestCase):
    def test_articles_pmc_gains_the_bucket_then_the_renderer(self):
        # V3.0：AWS 公开桶（匿名对象存储）排在 ptpmcrender 之前——后者批量 403。
        rows = normalize_candidate_urls([
            Candidate("europepmc", "https://europepmc.org/articles/pmc2095491?pdf=render",
                      doi="10.1/x", note="oa_pdf")])
        mirrors = [row for row in rows if row.note == "pmc_pdf"]
        self.assertEqual(len(mirrors), 2, rows)
        self.assertEqual(mirrors[0].url,
                         "https://pmc-oa-opendata.s3.amazonaws.com/PMC2095491.1/PMC2095491.1.pdf")
        self.assertIn("ptpmcrender.fcgi?accid=PMC2095491", mirrors[1].url)

    def test_mirror_is_added_once_per_url(self):
        candidate = Candidate("europepmc", "https://europepmc.org/articles/pmc2095491",
                              doi="10.1/x", note="oa_pdf")
        rows = normalize_candidate_urls([candidate, candidate])
        self.assertEqual(len([r for r in rows if r.note == "pmc_pdf"]), 2,
                         "同一条落地页只应补一次，两条镜像（桶 + 渲染）各一条")

    def test_other_urls_get_no_mirror(self):
        rows = normalize_candidate_urls([
            Candidate("x", "https://europepmc.org/articles/PPR12345", doi="10.1/y",
                      note="oa_pdf")])
        self.assertEqual([r.note for r in rows if r.note == "pmc_pdf"], [])


# --------------------------------------------------------------------------- #
# HttpTransport 接入
# --------------------------------------------------------------------------- #
class HttpTransportKeepAliveTests(unittest.TestCase):
    def test_default_timeout_is_twelve_seconds(self):
        self.assertEqual(HttpTransport().timeout, 12.0)

    def test_get_uses_the_pool_for_the_plain_transport(self):
        transport = HttpTransport(timeout=5.0)
        with mock.patch.object(transport._keepalive, "request",
                               return_value=(200, {}, b'{"results": []}')) as fake:
            response = transport.get("https://api.openalex.org", "/works", {"q": 1},
                                     lambda: False)
        self.assertEqual(response.status, 200)
        self.assertTrue(fake.called)
        self.assertEqual(response.body, b'{"results": []}')

    def test_subclasses_with_patched_open_stream_bypass_the_pool(self):
        class _Patched(HttpTransport):
            def open_stream(self, url, headers=None):        # noqa: D401 - 测试桩
                self.called = True
                raise AssertionError("子类覆写后必须走 open_stream")

        transport = _Patched(timeout=1.0)
        with mock.patch.object(transport._keepalive, "request",
                               side_effect=AssertionError("不该走连接池")):
            try:
                transport.get("https://api.openalex.org", "/works", {}, lambda: False)
            except AssertionError as exc:                     # open_stream 抛出的断言
                self.assertIn("必须走 open_stream", str(exc))

    def test_instance_level_patch_bypasses_the_pool(self):
        transport = HttpTransport(timeout=1.0)

        def boom(url, headers=None):
            raise AssertionError("实例补丁必须生效")

        transport.open_stream = boom
        with mock.patch.object(transport._keepalive, "request",
                               side_effect=AssertionError("不该走连接池")):
            with self.assertRaises(AssertionError):
                transport.get("https://api.openalex.org", "/works", {}, lambda: False)


# --------------------------------------------------------------------------- #
# 礼貌池邮箱只在内存里
# --------------------------------------------------------------------------- #
class PolitePoolEmailTests(unittest.TestCase):
    def test_env_email_is_used_in_memory_only(self):
        from litman.discovery.doi_service import Settings

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(cache_path=str(Path(tmp) / "c.json"))
            self.assertEqual(settings.email, "")
            with mock.patch.dict(os.environ, {"UNPAYWALL_EMAIL": "polite@example.org"}):
                client = orchestrator._make_client(settings, None)
            self.assertEqual(client.email, "polite@example.org")
            self.assertEqual(settings.email, "", "绝不能把环境变量写回设置对象")

    def test_explicit_email_wins_over_env(self):
        from litman.discovery.doi_service import Settings

        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(email="manual@example.org",
                                cache_path=str(Path(tmp) / "c.json"))
            with mock.patch.dict(os.environ, {"UNPAYWALL_EMAIL": "polite@example.org"}):
                client = orchestrator._make_client(settings, None)
            self.assertEqual(client.email, "manual@example.org")


if __name__ == "__main__":
    unittest.main()
