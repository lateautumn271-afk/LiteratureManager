"""V2.7-T1：Stage-2 全量 Keep-Alive、死镜像降级、零字节槽清理、CLI UTF-8 防崩。

六组覆盖：

1. ``KeepAlivePool.open_stream``：连接复用、跨主机重定向剥离 ``Authorization``、
   未读完 / 中途异常时绝不还池、旧空闲连接断连自愈；
2. ``HttpTransport.fetch_bytes`` + ``_JsonSourceAdapter._get_json``：7 个 JSON OA 源
   共用同一条连接；子类覆写 ``open_stream`` 必须绕开池；
3. ``StreamDownloader``：流式走池且 ``_opener`` 契约不变；最终失败清掉 0 字节槽；
4. PMC 备用直链（``ptpmcrender.fcgi`` → ``pmc.ncbi.nlm.nih.gov``）与
   ``_run_mirrors`` 的 ``max_attempts`` 降级；
5. ``cli``：受限（ASCII/GBK）stdout 下 ``--json`` 仍产出合法 JSON 且不崩；
6. ``identity._fold`` 的间隔变音符与 ``pdf_tech`` 长首页底栏采样。

全部离线：HTTP 只连测试自己起的 ``127.0.0.1`` 服务。
"""

import io
import json
import sys
import tempfile
import threading
import unittest
from argparse import Namespace
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman import cli  # noqa: E402
from litman.acquisition import sources as sources_mod  # noqa: E402
from litman.acquisition.downloader import StreamDownloader  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    HttpTransport,
    _JsonSourceAdapter,
    normalize_candidate_urls,
)
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.keepalive import KeepAliveError, KeepAlivePool  # noqa: E402
from litman.pipeline import orchestrator  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.validation import identity, pdf_tech  # noqa: E402


# --------------------------------------------------------------------------- #
# 本地回环服务
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):                       # noqa: N802 - http.server 约定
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
        if self.path.startswith("/missing"):
            body = b"not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = cfg.get("body") or json.dumps({"ok": True, "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", cfg.get("content_type", "application/json"))
        self.send_header("Content-Length", str(len(body)))
        if self.path.startswith("/close"):
            self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        if self.path.startswith("/drop"):
            # 声明 keep-alive 之后悄悄关掉：模拟服务端回收空闲连接
            self.close_connection = True


class _Server:
    def __init__(self, **cfg):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.cfg = {"ports": [], "auth": [], "paths": [], "target": "", **cfg}
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.httpd.server_address[1]

    @property
    def cfg(self):
        return self.httpd.cfg

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


# --------------------------------------------------------------------------- #
# 1. KeepAlivePool.open_stream
# --------------------------------------------------------------------------- #
class PooledStreamTests(unittest.TestCase):
    def test_second_stream_reuses_the_same_connection(self):
        with _Server() as server:
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            with pool.open_stream(server.base + "/json") as first:
                self.assertEqual(first.status, 200)
                first.read()
            with pool.open_stream(server.base + "/json") as second:
                self.assertEqual(second.status, 200)
                self.assertEqual(second.headers.get("content-type"), "application/json")
                second.read()
        self.assertEqual(server.cfg["ports"][0], server.cfg["ports"][1],
                         "两次流式请求必须复用同一条 TCP 连接")

    def test_headers_are_case_insensitive(self):
        with _Server() as server:
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            with pool.open_stream(server.base + "/json") as stream:
                self.assertIn("CONTENT-TYPE", stream.headers)
                self.assertEqual(stream.headers["Content-Length"],
                                 stream.headers.get("content-length"))
                stream.read()

    def test_unread_body_is_not_returned_to_the_pool(self):
        """403 / 发现是 HTML 时正文一个字节都没读：这条连接不可信。"""
        with _Server() as server:
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            with pool.open_stream(server.base + "/json") as stream:
                self.assertEqual(stream.status, 200)
                # 故意不 read()
            with pool.open_stream(server.base + "/json") as stream:
                stream.read()
        self.assertNotEqual(server.cfg["ports"][0], server.cfg["ports"][1],
                            "半读的连接绝不能还池")

    def test_exception_during_handling_discards_the_connection(self):
        with _Server() as server:
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            with self.assertRaises(RuntimeError):
                with pool.open_stream(server.base + "/json") as stream:
                    stream.read(4)
                    raise RuntimeError("boom")
            with pool.open_stream(server.base + "/json") as stream:
                stream.read()
        self.assertNotEqual(server.cfg["ports"][0], server.cfg["ports"][1])

    def test_stale_idle_connection_heals_transparently(self):
        with _Server() as server:
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            with pool.open_stream(server.base + "/drop") as first:
                first.read()
            # 服务端已把这条空闲连接关掉；下一次必须换新连接重试而不是抛异常
            with pool.open_stream(server.base + "/json") as second:
                self.assertEqual(second.status, 200)
                self.assertTrue(json.loads(second.read())["ok"])
        self.assertNotEqual(server.cfg["ports"][0], server.cfg["ports"][1])

    def test_cross_host_redirect_strips_authorization(self):
        with _Server() as target:
            with _Server() as origin:
                origin.cfg["target"] = target.base + "/json"
                pool = KeepAlivePool()
                self.addCleanup(pool.close)
                with pool.open_stream(origin.base + "/redirect",
                                      headers={"Authorization": "Bearer SECRET"}) as stream:
                    self.assertEqual(stream.status, 200)
                    stream.read()
        self.assertEqual(origin.cfg["auth"][0], "Bearer SECRET")
        self.assertEqual(target.cfg["auth"][0], "",
                         "跨主机重定向必须剥掉 Authorization")

    def test_connection_close_header_is_not_pooled(self):
        with _Server() as server:
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            with pool.open_stream(server.base + "/close") as stream:
                stream.read()
            with pool.open_stream(server.base + "/json") as stream:
                stream.read()
        self.assertNotEqual(server.cfg["ports"][0], server.cfg["ports"][1])

    def test_too_many_redirects_raises_keepalive_error(self):
        with _Server() as server:
            server.cfg["target"] = server.base + "/redirect"
            pool = KeepAlivePool()
            self.addCleanup(pool.close)
            with self.assertRaises(KeepAliveError):
                pool.open_stream(server.base + "/redirect")


# --------------------------------------------------------------------------- #
# 2. fetch_bytes / _JsonSourceAdapter
# --------------------------------------------------------------------------- #
class _MinimalTransport:
    """只有 open_stream 的极简替身：必须继续可用（不能强制要求 fetch_bytes）。"""

    mode = "HTTP"

    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def open_stream(self, url, headers=None):
        self.calls += 1
        return _FakeResponse(self.payload)


class _FakeResponse:
    def __init__(self, body, status=200):
        self._body = body
        self.status = status
        self.headers = {"Content-Type": "application/json"}

    def read(self, amt=None):
        return self._body if amt is None else self._body[:amt]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FetchBytesTests(unittest.TestCase):
    def test_fetch_bytes_uses_the_pool(self):
        transport = HttpTransport(timeout=5.0)
        with mock.patch.object(transport._keepalive, "request",
                               return_value=(200, {}, b"{}")) as fake:
            status, _headers, body = transport.fetch_bytes("https://api.openalex.org/x")
        self.assertEqual((status, body), (200, b"{}"))
        self.assertTrue(fake.called)
        self.assertEqual(fake.call_args.kwargs["timeout"], 5.0)
        self.assertIn("User-Agent", fake.call_args.kwargs["headers"])

    def test_fetch_bytes_bypasses_pool_when_open_stream_is_overridden(self):
        class _Patched(HttpTransport):
            def open_stream(self, url, headers=None):        # noqa: D401 - 测试桩
                raise AssertionError("子类覆写后必须走 open_stream")

        transport = _Patched(timeout=1.0)
        with mock.patch.object(transport._keepalive, "request",
                               side_effect=AssertionError("不该走连接池")):
            with self.assertRaises(AssertionError) as ctx:
                transport.fetch_bytes("https://api.openalex.org/x")
        self.assertIn("必须走 open_stream", str(ctx.exception))

    def test_json_adapter_reuses_one_connection_for_two_calls(self):
        with _Server() as server:
            transport = HttpTransport(timeout=5.0)
            self.addCleanup(transport._keepalive.close)
            adapter = _JsonSourceAdapter(transport)
            first, error, status = adapter._get_json(server.base + "/json")
            second, error2, status2 = adapter._get_json(server.base + "/json")
        self.assertIsNone(error)
        self.assertIsNone(error2)
        self.assertEqual((status, status2), (200, 200))
        self.assertTrue(first["ok"] and second["ok"])
        self.assertEqual(server.cfg["ports"][0], server.cfg["ports"][1],
                         "两次 JSON 请求必须复用一条连接")

    def test_json_adapter_reports_transport_error_from_the_pool(self):
        transport = HttpTransport(timeout=1.0)
        with mock.patch.object(transport._keepalive, "request",
                               side_effect=KeepAliveError("boom")):
            adapter = _JsonSourceAdapter(transport)
            payload, error, status = adapter._get_json("https://api.openalex.org/x")
        self.assertIsNone(payload)
        self.assertEqual((error, status), ("TRANSPORT_ERROR", None))

    def test_json_adapter_falls_back_for_minimal_transport(self):
        transport = _MinimalTransport(b'{"ok": true}')
        adapter = _JsonSourceAdapter(transport)
        payload, error, status = adapter._get_json("https://example.invalid/x")
        self.assertEqual((payload, error, status), ({"ok": True}, None, 200))
        self.assertEqual(transport.calls, 1)


# --------------------------------------------------------------------------- #
# 3. StreamDownloader 走池 + 零字节槽清理
# --------------------------------------------------------------------------- #
PDF_BYTES = b"%PDF-1.7\n" + (b"payload-" * 300) + b"\n%%EOF\n"


class _DownloadFixture:
    def __init__(self, tmp):
        self.base = Path(tmp)
        self.paths = init_portable_root(self.base / "portable")
        self.config = PortableConfig()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.base / "lib"))
        (self.base / "lib").mkdir(exist_ok=True)
        self.job = self.db.create_job("lib-a", "ACQUIRE")
        self.workspace = TempWorkspace(self.paths, self.config)
        self.item = self.db.add_job_item(self.job, "10.1234/alpha", "generic_open_pdf")

    def downloader(self, **kwargs):
        return StreamDownloader(self.workspace, self.db, self.config,
                                sleep=lambda _s: None, **kwargs)

    def close(self):
        self.db.close()


class StreamDownloaderTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.fx = _DownloadFixture(self._tmp.name)
        self.addCleanup(self.fx.close)

    def test_opener_contract_is_unchanged(self):
        plain = self.fx.downloader()
        self.assertIsNone(plain._opener)
        self.assertIs(plain._opener, plain._default_opener)
        self.assertIsNotNone(plain._keepalive)

        proxied = StreamDownloader(self.fx.workspace, self.fx.db,
                                   replace(self.fx.config, proxy_url="http://127.0.0.1:9"),
                                   sleep=lambda _s: None)
        self.assertIsNotNone(proxied._opener, "有代理时必须装 ProxyHandler opener")

        injected = self.fx.downloader(transport=object())
        self.assertIsNone(injected._keepalive, "transport 注入时不再叠一层池")

    def test_download_reuses_one_connection_for_many_candidates(self):
        with _Server(body=PDF_BYTES, content_type="application/pdf") as server:
            downloader = self.fx.downloader()
            self.addCleanup(downloader._keepalive.close)
            outcomes = [downloader.download(job_id=self.fx.job, item_id=self.fx.item,
                                            library_id="lib-a", doi="10.1234/alpha",
                                            url=server.base + "/paper.pdf", source="generic")
                        for _ in range(2)]
        self.assertTrue(all(outcome.ok for outcome in outcomes), outcomes)
        self.assertEqual(server.cfg["ports"][0], server.cfg["ports"][1],
                         "PDF 流也必须复用同一条连接")

    def test_zero_byte_slot_is_discarded_after_final_failure(self):
        with _Server() as server:
            downloader = self.fx.downloader()
            self.addCleanup(downloader._keepalive.close)
            outcome = downloader.download(job_id=self.fx.job, item_id=self.fx.item,
                                          library_id="lib-a", doi="10.1234/alpha",
                                          url=server.base + "/missing", source="generic")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "NOT_FOUND")
        leftovers = [p.name for p in Path(self.fx.paths.temp).iterdir()]
        self.assertEqual(leftovers, [], "0 字节 .part / .meta.json 必须清干净")

    def test_transport_error_from_pool_becomes_transport_error(self):
        downloader = self.fx.downloader()
        self.addCleanup(downloader._keepalive.close)
        with mock.patch.object(downloader._keepalive, "open_stream",
                               side_effect=KeepAliveError("nope")):
            outcome = downloader.download(job_id=self.fx.job, item_id=self.fx.item,
                                          library_id="lib-a", doi="10.1234/alpha",
                                          url="https://example.invalid/x.pdf", source="generic")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "TRANSPORT_ERROR")

    def test_peek_text_swallows_keepalive_error(self):
        downloader = self.fx.downloader()
        self.addCleanup(downloader._keepalive.close)
        with mock.patch.object(downloader._keepalive, "open_stream",
                               side_effect=KeepAliveError("nope")):
            self.assertIsNone(downloader.peek_text("https://example.invalid/x"))


# --------------------------------------------------------------------------- #
# 4. PMC 备用直链 + 镜像 max_attempts
# --------------------------------------------------------------------------- #
class PmcBackupTests(unittest.TestCase):
    def test_render_url_gains_no_waf_probe(self):
        """V2.8：pmc.ncbi 的 200 HTML 是反爬等待页，绝不再作为备用候选探进去。"""
        rows = normalize_candidate_urls([
            Candidate("europepmc",
                      "https://europepmc.org/backend/ptpmcrender.fcgi?accid=PMC2095491&blobtype=pdf",
                      doi="10.1/x", note="oa_pdf")])
        self.assertEqual([row for row in rows
                          if "pmc.ncbi.nlm.nih.gov" in row.url], [])
        self.assertEqual([row.note for row in rows if row.note == "pmc_pdf_backup"], [])

    def test_articles_landing_keeps_render_and_no_waf_probe(self):
        rows = normalize_candidate_urls([
            Candidate("europepmc", "https://europepmc.org/articles/pmc2095491",
                      doi="10.1/x", note="oa_pdf")])
        render = [row for row in rows if row.note == "pmc_pdf"]
        # V3.0：AWS 匿名桶排在渲染端点前面，渲染端点作为回退仍然保留。
        self.assertEqual(len(render), 2)
        self.assertEqual(render[0].url, sources_mod.pmc_s3_pdf_url("PMC2095491"))
        self.assertIn("ptpmcrender.fcgi?accid=PMC2095491", render[1].url)
        self.assertEqual([row for row in rows
                          if "pmc.ncbi.nlm.nih.gov" in row.url], [],
                         "/articles/pmcXXXX 不再追加 NCBI WAF 探测链接")

    def test_backup_url_helper_is_still_exported(self):
        """函数本身保留导出（兼容外部导入），只是不再进候选队列。"""
        self.assertEqual(sources_mod.pmc_backup_pdf_url("PMC2095491"),
                         "https://pmc.ncbi.nlm.nih.gov/articles/PMC2095491/pdf/")

    def test_unrelated_urls_gain_no_backup(self):
        rows = normalize_candidate_urls([
            Candidate("x", "https://example.org/articles/PPR12345", doi="10.1/y",
                      note="oa_pdf")])
        self.assertEqual([r for r in rows if r.note.startswith("pmc_pdf")], [])


class _StubDb:
    class _Conn:
        @staticmethod
        def execute(*_args, **_kwargs):
            class _Row(dict):
                pass
            return mock.Mock(fetchone=lambda: _Row(library_id="lib-a"))

    _conn = _Conn()

    def __init__(self):
        self.attempts = []

    def record_source_attempt(self, item_id, source, url, status, code):
        self.attempts.append((source, url, status, code))


class _StubDownloader:
    def __init__(self, codes):
        self.codes = list(codes)
        self.calls = []

    def download(self, **kwargs):
        self.calls.append(kwargs)
        code = self.codes[len(self.calls) - 1]
        return Namespace(ok=False, path="", code=code, reason=code, http_status=403)


class _LegacyDownloader:
    """不接受 max_attempts 的旧式替身：必须自动回退。"""

    def __init__(self):
        self.calls = []

    def download(self, *, job_id, item_id, library_id, doi, url, source):
        self.calls.append(url)
        return Namespace(ok=False, path="", code="FORBIDDEN", reason="FORBIDDEN",
                         http_status=403)


class MirrorAttemptBudgetTests(unittest.TestCase):
    def _run(self, downloader, count):
        pending = [Candidate("generic", "https://example.org/p%d.pdf" % index,
                             doi="10.1/x") for index in range(count)]
        state = {"tried": set(), "expanded": set(), "worst": None, "budget": 10}
        record = Namespace(doi="10.1/x")
        return orchestrator._run_mirrors(
            pending, state=state, record=record, item_id=1, downloader=downloader,
            db=_StubDb(), validator_backend=None, target=None), state

    def test_non_primary_mirror_gets_a_single_attempt_when_backup_exists(self):
        downloader = _StubDownloader(["FORBIDDEN"] * 3)
        self._run(downloader, 3)
        self.assertEqual([call["max_attempts"] for call in downloader.calls], [1, 1, 2],
                         "最后一个镜像才值得重试两次")

    def test_openalex_content_always_gets_two_attempts(self):
        downloader = _StubDownloader(["FORBIDDEN"] * 2)
        pending_state = {"tried": set(), "expanded": set(), "worst": None, "budget": 10}
        pending = [Candidate("openalex_content", "https://content.openalex.org/a.pdf",
                             doi="10.1/x"),
                   Candidate("openalex_content", "https://content.openalex.org/b.pdf",
                             doi="10.1/x")]
        orchestrator._run_mirrors(pending, state=pending_state, record=Namespace(doi="10.1/x"),
                                  item_id=1, downloader=downloader, db=_StubDb(),
                                  validator_backend=None, target=None)
        self.assertEqual([call["max_attempts"] for call in downloader.calls], [2, 2])

    def test_stub_without_max_attempts_still_works(self):
        downloader = _LegacyDownloader()
        self._run(downloader, 2)
        self.assertEqual(len(downloader.calls), 2, "TypeError 后必须回退重调")


# --------------------------------------------------------------------------- #
# 5. CLI UTF-8 安全
# --------------------------------------------------------------------------- #
class _StrictStream(io.TextIOWrapper):
    """ASCII 严格模式：任何非 ASCII 字符都会抛 UnicodeEncodeError。"""

    def __init__(self):
        self._raw = io.BytesIO()
        super().__init__(self._raw, encoding="ascii", errors="strict",
                         newline="\n", write_through=True)

    def bytes(self) -> bytes:
        self.flush()
        return self._raw.getvalue()


class CliEncodingTests(unittest.TestCase):
    def test_json_output_survives_ascii_only_stdout(self):
        stream = _StrictStream()
        with mock.patch.object(sys, "stdout", stream):
            cli._emit({"title": "Simurv\xa04.1 — ünïcode", "ok": True}, True)
        payload = json.loads(stream.bytes().decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertIn("Simurv", payload["title"])

    def test_text_output_replaces_unencodable_characters(self):
        stream = _StrictStream()
        with mock.patch.object(sys, "stdout", stream):
            cli._emit({"title": "Simurv\xa04.1"}, False)
        self.assertIn("Simurv", stream.bytes().decode("ascii", "replace"))

    def test_configure_stdio_utf8_tolerates_streams_without_reconfigure(self):
        with mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            cli._configure_stdio_utf8()          # 不抛异常即通过

    def test_main_error_path_emits_valid_json(self):
        class _Parser:
            @staticmethod
            def parse_args(_argv):
                return Namespace(json=True, func=lambda _args: (_ for _ in ()).throw(
                    RuntimeError("bad \xa0 title")))

        stream = _StrictStream()
        with mock.patch.object(cli, "build_parser", return_value=_Parser()), \
                mock.patch.object(sys, "stdout", stream):
            code = cli.main([])
        self.assertEqual(code, cli.EXIT_RUNTIME)
        payload = json.loads(stream.bytes().decode("utf-8"))
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "RuntimeError")


# --------------------------------------------------------------------------- #
# 6. identity 变音符 + pdf_tech 长首页
# --------------------------------------------------------------------------- #
class FoldDiacriticsTests(unittest.TestCase):
    def test_spacing_diaeresis_is_removed(self):
        self.assertEqual(identity._fold("Lu\u00a8thi"), "luthi")
        self.assertEqual(identity._fold("Lüthi"), "luthi")
        self.assertEqual(identity._fold("Lu\u00a8thi"), identity._fold("Lüthi"))

    def test_author_matches_through_the_broken_umlaut(self):
        target = identity.WorkTarget(
            title="High-resolution carbon dioxide concentration record",
            first_author_family="Lüthi", year=2008, kind="ARTICLE")
        text = ("High-resolution carbon dioxide concentration record 650,000-800,000\n"
                "years before present\nD. Lu\u00a8thi, M. Le Floch\n2008")
        result = identity.classify_identity({}, text, target, page_count=12)
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")
        self.assertTrue(result.evidence["fields"]["author_family_found"])


class _Pixmap:
    width = 48
    height = 48
    samples = b"\x20" * (48 * 48)


class _FakeBackend:
    name = "fake"

    def __init__(self, pages):
        self.pages = pages

    def open(self, _path):
        return object()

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
        return {}

    def close(self, _doc):
        pass


def _run_tech(pages):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sample.pdf"
        path.write_bytes(b"%PDF-1.7\n% payload\n")
        return pdf_tech.validate_pdf_technical(path, backend=_FakeBackend(pages))


class LongFirstPageSamplingTests(unittest.TestCase):
    def test_dense_first_page_keeps_its_bottom_matter(self):
        body = "word " * 1100                      # ≈5500 字符，模拟 Nature 单页
        first = body[:5500] + "Vol 437|15 September 2005|doi:10.1038/nature03959"
        last = "References\n1. Smith 10.1016/j.fake.2005.01.001\n"
        result = _run_tech([first, "2\nMethods\n" + "x" * 3000, last])
        self.assertIn("10.1038/nature03959", result.text_sample,
                      "长首页底栏的 DOI 必须被采样到")
        self.assertIn("15 September 2005", result.text_sample)
        self.assertNotIn("10.1016/j.fake.2005.01.001", result.text_sample)
        self.assertLessEqual(len(result.text_sample), 5000)

    def test_dense_single_page_sample_stays_within_3500(self):
        first = ("word " * 1200)[:5700] + "doi:10.1038/nature03959"
        result = _run_tech([first])
        self.assertIn("10.1038/nature03959", result.text_sample)
        self.assertLessEqual(len(result.text_sample), 3500)

    def test_short_first_page_keeps_the_old_layout(self):
        first = "Title line\n" + "a" * 1000
        second = "SECOND-HEAD-" + "b" * 3000
        result = _run_tech([first, second, "References\n10.1/fake\n"])
        self.assertIn("SECOND-HEAD-", result.text_sample)
        self.assertIn("a" * 1000, result.text_sample)
        self.assertNotIn("10.1/fake", result.text_sample)
        self.assertLessEqual(len(result.text_sample), 5000)


if __name__ == "__main__":
    unittest.main()
