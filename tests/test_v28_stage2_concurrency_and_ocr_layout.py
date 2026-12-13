"""V2.8-T1：Stage-2 有界 3 并发、PMC WAF 止损、早期 OCR 同行碎词修复。

五组覆盖：

1. ``TempWorkspace`` 多线程 ``allocate``/``release``/``discard`` 无竞态、预算准确；
2. ``StreamDownloader.download_isolated`` 零 DB 调用、脱敏 ``attempts``、
   0 字节失败自动清理槽；
3. ``execute_bib_records`` 并发 Stage-2：真实并发、输出顺序与输入一致、
   遥测与归档都在主线程写库、``should_stop()`` 边界、自定义 ``downloader``
   仍走同步路径；
4. ``_landing_expansion_allowed`` 不再对 ``pmc.ncbi.nlm.nih.gov`` 的 WAF 等待页
   发 ``peek_text``；
5. ``pdf_text`` 的同行连段样本与同栏碎词合并（3 栏不交错、``find_section`` 命中）。

全部离线：HTTP 只连测试自己起的 ``127.0.0.1`` 服务。
"""

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman.acquisition.downloader import StreamDownloader  # noqa: E402
from litman.acquisition.sources import Candidate  # noqa: E402
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery import pdf_refs, pdf_text  # noqa: E402
from litman.discovery.bib_record import BibRecord  # noqa: E402
from litman.pipeline import orchestrator  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402

try:                                    # 只在装了 extra 的环境里跑真实 PDF 用例
    import pymupdf
except Exception:                       # noqa: BLE001
    pymupdf = None

PDF_STUB = b"%PDF-1.7\n" + (b"payload-" * 200) + b"\n%%EOF\n"


def _make_pdf(path: Path, lines) -> Path:
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 18
    doc.save(str(path))
    doc.close()
    return path


# --------------------------------------------------------------------------- #
# 1. TempWorkspace 线程安全
# --------------------------------------------------------------------------- #
class TempWorkspaceThreadSafetyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.paths = init_portable_root(base / "portable")
        self.workspace = TempWorkspace(self.paths, PortableConfig())

    def test_concurrent_allocate_release_discard_keeps_accounting_exact(self):
        errors = []
        released_bytes = []
        keep = []

        def worker(thread_index):
            try:
                for round_index in range(5):
                    item_id = thread_index * 100 + round_index
                    slot = self.workspace.allocate(job_id=1, item_id=item_id,
                                                   source="generic")
                    slot.path.write_bytes(b"x" * 32)
                    if round_index % 2 == 0:
                        self.workspace.release(slot)
                        released_bytes.append(32)
                    else:
                        self.workspace.discard(slot)
                        keep.append(slot)
            except Exception as exc:                     # noqa: BLE001 - 收集后统一断言
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(errors, [])
        self.assertEqual(len(released_bytes), 8 * 3, "release 次数必须与偶数列一致")
        self.assertEqual(len(list(Path(self.paths.temp).glob("*.part"))), 8 * 3,
                         "discard 必须真的删掉槽位")
        self.assertEqual(self.workspace.usage(), sum(released_bytes),
                         "usage() 必须等于仍在盘的已 release 字节数")


# --------------------------------------------------------------------------- #
# 2. download_isolated
# --------------------------------------------------------------------------- #
class _NoDb:
    """任何属性访问都视为"工作线程碰了 DB"，直接炸掉。"""

    def __getattr__(self, name):
        raise AssertionError("download_isolated 不得触碰 db（访问了 %s）" % name)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):                       # noqa: N802 - http.server 约定
        cfg = self.server.cfg
        cfg["paths"].append(self.path)
        if self.path.startswith("/ok"):
            body = cfg.get("body") or PDF_STUB
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        body = b"nope"
        self.send_response(404)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Server:
    def __init__(self, **cfg):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.cfg = {"paths": [], **cfg}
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


class DownloadIsolatedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.paths = init_portable_root(Path(self._tmp.name) / "portable")
        self.config = PortableConfig()
        self.workspace = TempWorkspace(self.paths, self.config)

    def _downloader(self):
        downloader = StreamDownloader(self.workspace, _NoDb(), self.config,
                                      sleep=lambda _s: None)
        self.addCleanup(downloader._keepalive.close)
        return downloader

    def test_success_returns_sanitized_attempts_without_touching_db(self):
        with _Server() as server:
            outcome, attempts = self._downloader().download_isolated(
                job_id=7, item_id=11, doi="10.1/x", url=server.base + "/ok.pdf")
        self.assertTrue(outcome.ok, outcome)
        self.assertEqual(outcome.code, "DOWNLOADED")
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]["code"], "DOWNLOADED")
        self.assertEqual(attempts[0]["source"], "generic_open_pdf")
        self.assertTrue(attempts[0]["url"].startswith("http://127.0.0.1:"))
        self.assertEqual(attempts[0]["http_status"], 200)

    def test_failure_leaves_no_zero_byte_slot(self):
        with _Server() as server:
            outcome, attempts = self._downloader().download_isolated(
                job_id=7, item_id=12, doi="10.1/x", url=server.base + "/missing.pdf")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "NOT_FOUND")
        self.assertEqual(attempts[-1]["code"], "NOT_FOUND")
        self.assertEqual([p.name for p in Path(self.paths.temp).iterdir()], [],
                         "0 字节 .part / .meta.json 必须清干净")

    def test_attempts_carry_no_credentials(self):
        with _Server() as server:
            _outcome, attempts = self._downloader().download_isolated(
                job_id=7, item_id=13, doi="10.1/x",
                url=server.base + "/ok.pdf?mailto=someone@example.org")
        self.assertTrue(attempts)
        self.assertNotIn("someone@example.org", json.dumps(attempts))


# --------------------------------------------------------------------------- #
# 3. execute_bib_records 并发 Stage-2
# --------------------------------------------------------------------------- #
ALPHA = "10.1234/alpha"
BETA = "10.1234/beta"
GAMMA = "10.1234/gamma"


def _record(doi, title, author, year):
    return BibRecord(doi=doi, title=title, first_author_family=author, authors=(author,),
                     year=year, confirmation_status="confirmed", decided_by="auto",
                     source="crossref", tier="A")


class _Chain:
    """带 allow_prefetch 的聚合链替身：按 DOI 给出各自的本地 PDF 直链。"""

    allow_prefetch = True
    adapters = ()

    def __init__(self, mapping):
        self.mapping = {key.casefold(): value for key, value in mapping.items()}
        self.calls = []

    def collect_candidates(self, doi, *, item_id="0", **_kwargs):
        self.calls.append((doi, item_id))
        return list(self.mapping.get(doi.casefold(), ())), []


#: Wave 39A 起「同域名严格串行」是硬契约，所以"跨条目并发"只能用**不同主机名**来
#: 证明。这些名字在 DNS 里不存在，:func:`_resolve_loopback_aliases` 把它们直接指回
#: 127.0.0.1——离线、无解析延迟，也不会像 ``localhost`` 那样先撞 ``::1``。
_LOOPBACK_ALIAS_SUFFIX = ".litman.test"
_real_getaddrinfo = socket.getaddrinfo


def _resolve_loopback_aliases(host, *args, **kwargs):
    if isinstance(host, str) and host.endswith(_LOOPBACK_ALIAS_SUFFIX):
        return _real_getaddrinfo("127.0.0.1", *args, **kwargs)
    return _real_getaddrinfo(host, *args, **kwargs)


def _alias_bases(server_base, count):
    """把同一个本地服务暴露成 ``count`` 个不同主机名的 base URL。"""
    port = server_base.rsplit(":", 1)[-1]
    return ["http://host%d%s:%s" % (index, _LOOPBACK_ALIAS_SUFFIX, port)
            for index in range(count)]


class _SyncChain(_Chain):
    """不带 allow_prefetch：既有同步路径（自定义链必须走这里）。"""

    allow_prefetch = False


class _PdfServer(_Handler):
    def do_GET(self):                       # noqa: N802
        cfg = self.server.cfg
        cfg["paths"].append(self.path)
        # V2.8.1：记录「请求到达时刻」，用来证明慢任务不会把后续条目堵在队列里。
        cfg["arrivals"][self.path] = time.monotonic()
        with cfg["lock"]:
            cfg["inflight"] += 1
            cfg["max_inflight"] = max(cfg["max_inflight"], cfg["inflight"])
        try:
            time.sleep(cfg["delays"].get(self.path, cfg.get("delay", 0.0)))
            body = cfg["bodies"].get(self.path)
            if body is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        finally:
            with cfg["lock"]:
                cfg["inflight"] -= 1


class _PdfServerCtx(_Server):
    def __init__(self, bodies, delay=0.0, delays=None):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _PdfServer)
        self.httpd.cfg = {"paths": [], "bodies": bodies, "delay": delay,
                          "delays": dict(delays or {}), "arrivals": {},
                          "inflight": 0, "max_inflight": 0, "lock": threading.Lock()}
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class ParallelStage2Tests(unittest.TestCase):
    TITLES = {
        ALPHA: "Chromatin assembly pathways in dividing cells",
        BETA: "Ribosome profiling reveals paused translation",
        GAMMA: "Membrane curvature sensing by BAR domains",
    }

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.config = PortableConfig()
        self.db = Database(self.paths.root)
        self.addCleanup(self.db.close)
        self.lib = self.base / "lib"
        self.lib.mkdir()
        self.db.register_library("lib-a", "A", str(self.lib))
        self.records = [
            _record(ALPHA, self.TITLES[ALPHA], "Smith", 2020),
            _record(BETA, self.TITLES[BETA], "Jones", 2019),
            _record(GAMMA, self.TITLES[GAMMA], "Wei", 2021),
        ]
        self.bodies = {}
        for index, record in enumerate(self.records):
            pdf = _make_pdf(self.base / ("p%d.pdf" % index),
                            ["doi:%s" % record.doi, record.title,
                             "%s Wei" % record.first_author_family, str(record.year)])
            self.bodies["/p%d.pdf" % index] = pdf.read_bytes()

    def _chain(self, chain_cls=_Chain):
        mapping = {record.doi: [Candidate("fake", "/p%d.pdf" % index, doi=record.doi,
                                          note="oa_pdf")]
                   for index, record in enumerate(self.records)}
        return chain_cls(mapping)

    def test_records_download_concurrently_and_keep_input_order(self):
        with _PdfServerCtx(self.bodies, delay=0.35) as server, \
                mock.patch("socket.getaddrinfo", _resolve_loopback_aliases):
            # Wave 39A 起「同域名严格串行」：三条都打到 127.0.0.1 时并发重叠既不
            # 可能也不该出现（那是礼貌间隔得以成立的前提）。所以要验证 stage-2 的
            # 跨条目并发，URL 的主机名必须真的互不相同——三个别名指回同一个本地
            # 服务，三个工作线程因此能同时在外面飞。
            bases = _alias_bases(server.base, len(self.records))
            mapping = {record.doi: [Candidate("fake", bases[index] + "/p%d.pdf" % index,
                                              doi=record.doi, note="oa_pdf")]
                       for index, record in enumerate(self.records)}
            chain = _Chain(mapping)
            started = time.monotonic()
            result = orchestrator.execute_bib_records(
                self.db, self.paths, self.config, "lib-a", self.records,
                source_chain=chain, allow_network=True)
            elapsed = time.monotonic() - started

        self.assertEqual(result.stage, "COMPLETED")
        self.assertEqual(result.counts["archived_new"], 3, result.items)
        self.assertGreaterEqual(server.cfg["max_inflight"], 2,
                                "三个不同主机名必须出现真实并发重叠")
        self.assertGreaterEqual(elapsed, 0.35)
        self.assertLess(elapsed, 0.35 * 3, "全串行会 >= 1.05s，跨主机并发必须明显更快")
        self.assertEqual([item["doi"] for item in result.items],
                         [record.doi for record in self.records],
                         "输出顺序必须与 records 严格一致")
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 3)

    def test_telemetry_and_archive_happen_on_the_main_thread(self):
        main_thread = threading.current_thread().ident
        recorded = []
        original = self.db.record_source_attempt

        def spy(*args, **kwargs):
            recorded.append(threading.current_thread().ident)
            return original(*args, **kwargs)

        with _PdfServerCtx(self.bodies) as server:
            mapping = {record.doi: [Candidate("fake", server.base + "/p%d.pdf" % index,
                                              doi=record.doi, note="oa_pdf")]
                       for index, record in enumerate(self.records)}
            with mock.patch.object(self.db, "record_source_attempt", side_effect=spy):
                result = orchestrator.execute_bib_records(
                    self.db, self.paths, self.config, "lib-a", self.records,
                    source_chain=_Chain(mapping), allow_network=True)
        self.assertEqual(result.counts["archived_new"], 3, result.items)
        self.assertTrue(recorded, "attempts 必须被回放到 source_attempts")
        self.assertEqual(set(recorded), {main_thread}, "所有 DB 写入都必须在主线程")

    def test_should_stop_pauses_with_exact_remaining(self):
        with _PdfServerCtx(self.bodies) as server:
            mapping = {record.doi: [Candidate("fake", server.base + "/p%d.pdf" % index,
                                              doi=record.doi, note="oa_pdf")]
                       for index, record in enumerate(self.records)}
            seen = {"count": 0}

            def should_stop():
                seen["count"] += 1
                return seen["count"] > 1          # 第 2 条开始前就叫停

            result = orchestrator.execute_bib_records(
                self.db, self.paths, self.config, "lib-a", self.records,
                source_chain=_Chain(mapping), allow_network=True, should_stop=should_stop)
        self.assertEqual(result.stage, "PAUSED")
        self.assertEqual(result.counts["total"], 1)
        self.assertEqual(result.counts["remaining"], len(self.records) - 1)

    def test_stage2_workers_forward_skip_sources(self):
        """V2.8.1：工作线程必须把 ``skip_sources`` 透传给 ``collect_candidates``。

        V2.8.0 在 ``_fetch_and_validate_isolated`` 里写死 ``skip_sources=None``，
        预取已经覆盖的 ``openalex_content``/``openalex`` 会在每条非快车道 DOI 上
        再问一遍。这里把预取缓存桩成只命中 ALPHA，断言 ALPHA 带跳过集、BETA 不带。
        """
        skip = {"openalex_content", "openalex"}
        cached = {ALPHA.casefold(): {"query": ALPHA}}
        seen: dict = {}
        # Wave 38A：执行路径改了观察点。旧断言盯的是 ``_collect_candidates``，
        # 但它现在的唯一职责就是"调 ``_collect_candidates_with_trail`` 再丢掉 trail"，
        # 而 Stage-2 两条路径都直接调后者（因为冷却跨过的源要靠 trail 落库）。
        # 断言的原意——"预取命中过的 DOI 必须把 skip_sources 透传到 collect_candidates"
        # ——没有变，只是换到真正被调用的那个函数上验证。
        original = orchestrator._collect_candidates_with_trail

        def spy(chain, doi, item_id, skip_sources=None):
            seen[doi.casefold()] = skip_sources
            return original(chain, doi, item_id, skip_sources=skip_sources)

        with _PdfServerCtx(self.bodies) as server:
            mapping = {record.doi: [Candidate("fake", server.base + "/p%d.pdf" % index,
                                              doi=record.doi, note="oa_pdf")]
                       for index, record in enumerate(self.records)}
            with mock.patch.object(orchestrator, "_prefetch_openalex_batch",
                                   return_value=(cached, skip)), \
                 mock.patch.object(orchestrator, "_collect_candidates_with_trail",
                                   side_effect=spy):
                result = orchestrator.execute_bib_records(
                    self.db, self.paths, self.config, "lib-a", self.records,
                    source_chain=_Chain(mapping), allow_network=True)
        self.assertEqual(result.counts["archived_new"], 3, result.items)
        self.assertEqual(seen.get(ALPHA.casefold()), skip,
                         "预取命中过的 DOI 必须在工作线程里继续跳过已覆盖的源")
        self.assertIsNone(seen.get(BETA.casefold()),
                          "未命中预取的 DOI 不能带跳过集，否则会漏掉单条回退")

    def test_slow_first_item_does_not_idle_the_pool_and_keepalive_is_closed(self):
        """V2.8.1：队头阻塞 + 内部 downloader 的连接池收尾。

        首条闭源 403 级等待会卡住主线程的 ``future.result()``；若提交窗口只有
        ``stage2_workers``，其余条目根本还没进池，两个工作线程只能空转。窗口放宽到
        ``stage2_workers * 2`` 后，慢条目等待期内所有后续条目都已发出。
        """
        records = [
            _record("10.9999/slow.%d" % index, "Hotfix probe paper number %d" % index,
                    "Tester", 2020 + index)
            for index in range(6)
        ]
        bodies = {}
        for index, record in enumerate(records):
            pdf = _make_pdf(self.base / ("slow%d.pdf" % index),
                            ["doi:%s" % record.doi, record.title,
                             "%s Tester" % record.first_author_family, str(record.year)])
            bodies["/slow%d.pdf" % index] = pdf.read_bytes()

        created = []

        class _Tracking(StreamDownloader):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        delay = 0.8
        with _PdfServerCtx(bodies, delays={"/slow0.pdf": delay}) as server, \
                mock.patch("socket.getaddrinfo", _resolve_loopback_aliases):
            # 慢条目占住自己那把 host lock（Wave 39A：同域名严格串行）；其余五条各
            # 用一个不同主机名指回同一个本地服务，于是它们既进得了池、又不会被慢
            # 条目挡住。这里要看的是"后台条目有没有及时发出去"，不是"同域能不能并发"。
            bases = _alias_bases(server.base, len(records))
            mapping = {}
            for index, record in enumerate(records):
                mapping[record.doi] = [Candidate("fake", bases[index] + "/slow%d.pdf" % index,
                                                 doi=record.doi, note="oa_pdf")]
            with mock.patch.object(orchestrator, "StreamDownloader", _Tracking):
                result = orchestrator.execute_bib_records(
                    self.db, self.paths, self.config, "lib-a", records,
                    source_chain=_Chain(mapping), allow_network=True)
            arrivals = dict(server.cfg["arrivals"])

        self.assertEqual(result.counts["archived_new"], len(records), result.items)
        self.assertEqual(len(created), 1, "内部只应创建一个 downloader")
        slow_started = arrivals["/slow0.pdf"]
        early = [path for path, at in arrivals.items()
                 if path != "/slow0.pdf" and at < slow_started + delay * 0.75]
        self.assertGreaterEqual(
            len(early), 5,
            "慢条目等待期内，后续条目必须已经进池（窗口 = stage2_workers*2）；"
            "窗口只有 stage2_workers 时这里最多 2 条")
        pool = created[0]._keepalive
        self.assertIsNotNone(pool, "纯生产路径应启用 Keep-Alive 池")
        self.assertTrue(pool._closed, "作业结束后必须关闭内部连接池，否则留 unclosed socket")
        self.assertEqual(pool._idle, {}, "关闭后不得残留空闲连接")

    def test_custom_downloader_keeps_the_synchronous_path(self):
        class _StubDownloader:
            def __init__(self):
                self.calls = []

            def download(self, **kwargs):
                self.calls.append(kwargs["url"])
                from litman.acquisition.downloader import DownloadOutcome
                return DownloadOutcome(False, "NOT_FOUND", http_status=404)

        stub = _StubDownloader()
        with mock.patch.object(orchestrator, "_fetch_and_validate_isolated",
                               side_effect=AssertionError("替身必须走同步路径")):
            result = orchestrator.execute_bib_records(
                self.db, self.paths, self.config, "lib-a", self.records,
                source_chain=_SyncChain(self._chain().mapping),
                downloader=stub, allow_network=True)
        self.assertEqual(result.stage, "COMPLETED")
        self.assertTrue(stub.calls, "自定义 downloader 必须被调用")


# --------------------------------------------------------------------------- #
# 4. PMC WAF 止损
# --------------------------------------------------------------------------- #
class PmcWafTests(unittest.TestCase):
    def _html_outcome(self):
        from litman.acquisition.downloader import DownloadOutcome
        return DownloadOutcome(False, "HTML_NOT_PDF", http_status=200)

    def test_pmc_waiting_page_is_not_expanded(self):
        candidate = Candidate("pmc", "https://pmc.ncbi.nlm.nih.gov/articles/PMC1/pdf/",
                              note="pmc_pdf")
        self.assertFalse(orchestrator._landing_expansion_allowed(
            candidate, candidate.url, self._html_outcome()))

    def test_other_open_hosts_still_expand(self):
        candidate = Candidate("repo", "https://eprints.example.org/item/1", note="oa_landing")
        self.assertTrue(orchestrator._landing_expansion_allowed(
            candidate, candidate.url, self._html_outcome()))


# --------------------------------------------------------------------------- #
# 5. 早期 OCR 版式
# --------------------------------------------------------------------------- #
def _span(text, x0, x1, y0=100.0):
    return {"text": text, "bbox": (x0, y0, x1, y0 + 10.0), "size": 9.0}


def _word_spans(words, start_x, y0=100.0, step=42.0):
    return [_span(word, start_x + index * step, start_x + index * step + 40.0, y0=y0)
            for index, word in enumerate(words)]


class OcrLayoutTests(unittest.TestCase):
    def test_word_split_row_votes_once_per_column(self):
        """同一视觉行被拆成每词一个 block 时，只按「连段起点」投票。"""
        raw = []
        for row in range(6):
            for col_x in (48.0, 234.0, 414.0):
                raw.append((0, _word_spans(["alpha", "beta", "gamma"], col_x,
                                           y0=100.0 + row * 20.0)))
        starts = pdf_text._row_segment_starts(raw)
        self.assertEqual(sorted(set(round(x) for x in starts)), [48, 234, 414],
                         "碎词中间起点不得进入栏样本")
        edges = pdf_text._column_edges(starts, 600.0)
        self.assertEqual(edges, [48, 234, 414], "三个真实栏峰必须全部浮现")
        cols = {pdf_text._col_index(x, edges) for x in (48.0, 234.0, 414.0)}
        self.assertEqual(len(cols), 3, "三栏必须切出三个不同栏号")

    def test_real_column_gap_is_not_merged(self):
        """真实栏缝 >12pt 必须保持断开，否则 3 栏会被连成 1 栏。"""
        raw = [(0, [_span("left-column-text", 48.0, 200.0)]),
               (0, [_span("right-column-text", 234.0, 380.0)])]
        starts = pdf_text._row_segment_starts(raw)
        self.assertEqual(sorted(round(x) for x in starts), [48, 234])

    def test_same_row_fragments_merge_inside_one_column(self):
        y = 300.0
        fragments = [_span("1.", 48.0, 56.0, y), _span("Smith,", 60.0, 92.0, y),
                     _span("J.", 95.0, 103.0, y), _span("(1975).", 106.0, 140.0, y)]
        lines = [pdf_text.Line(page=0, block=index, x0=sp["bbox"][0], y0=sp["bbox"][1],
                               x1=sp["bbox"][2], y1=sp["bbox"][3], size=9.0,
                               text=sp["text"], col=0)
                 for index, sp in enumerate(fragments)]
        merged = pdf_text._merge_same_row_lines(lines)
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].text, "1. Smith, J. (1975).")
        self.assertEqual((merged[0].x0, merged[0].x1), (48.0, 140.0))

    def test_merge_never_crosses_columns(self):
        y = 300.0
        lines = [pdf_text.Line(page=0, block=0, x0=48.0, y0=y, x1=200.0, y1=y + 10,
                               size=9.0, text="left column", col=0),
                 pdf_text.Line(page=0, block=1, x0=234.0, y0=y, x1=380.0, y1=y + 10,
                               size=9.0, text="right column", col=1)]
        merged = pdf_text._merge_same_row_lines(lines)
        self.assertEqual([line.text for line in merged], ["left column", "right column"])

    def test_reference_section_is_found_after_merging(self):
        """Grigliatti 1972 形态：每行拆成 4 个碎词，合并后 find_section 才数得够。"""
        y = 200.0
        entries = [
            "1. Smith, J. (1975). Chromosome structure. Genetics 80, 123-145.",
            "2. Jones, A. (1976). Salivary gland chromosomes. J. Cell Sci. 20, 11-25.",
            "3. Wei, L. (1977). Polytene mapping. Chromosoma 60, 45-60.",
            "4. Brown, R. (1978). Banding patterns. Nature 271, 300-305.",
            "5. Davis, M. (1979). Puffing activity. Dev. Biol. 70, 88-99.",
            "6. Evans, K. (1980). Larval salivary glands. Cell 19, 200-210.",
        ]
        lines = [pdf_text.Line(page=0, block=0, x0=48.0, y0=y - 20, x1=120.0, y1=y - 10,
                               size=10.0, text="REFERENCES", col=0)]
        for index, entry in enumerate(entries):
            words = entry.split()
            fragments = []
            for word_index, word in enumerate(words):
                x0 = 48.0 + word_index * 14.0
                fragments.append(pdf_text.Line(
                    page=0, block=index + 1, x0=x0, y0=y + index * 20,
                    x1=x0 + 12.0, y1=y + index * 20 + 10, size=9.0,
                    text=word, col=0))
            lines.extend(fragments)
        merged = pdf_text._merge_same_row_lines(lines)
        self.assertEqual(len(merged), len(entries) + 1)
        section = pdf_refs.find_section(merged)
        self.assertGreaterEqual(len(section), len(entries),
                                "合并后 REFERENCES 区必须完整识别出 6 条引文")


# --------------------------------------------------------------------------- #
# 6. V2.8.1 分栏采样优先级回归（Hong 1995 vs Grigliatti 1972 / Blackwood 1998）
# --------------------------------------------------------------------------- #
class ColumnPriorityTests(unittest.TestCase):
    """正常双栏页必须继续走 ``block_x0`` 采样，只有碎词页才换同行连段样本。"""

    WIDTH = 595.0

    def _clean_two_column_page(self):
        """``Hong 1995`` 第 7 页形态：32 个视觉行、64 条原始行、8 个 block。

        其中 8 行右栏短行右移到 432pt（右对齐的页码/短尾行）。V2.8.0 无条件用
        同行连段样本，这 8 票刚好压过 10% 阈值，被误判成第 3 栏，右栏正文被劈开。
        """
        raw, block_x0 = [], {}
        for row in range(32):
            y0 = 60.0 + row * 12.0
            raw.append((row % 4, [_span("left column body text", 48.0, 280.0, y0)]))
            right_x0 = 432.0 if row % 4 == 0 else 306.0
            raw.append((4 + row % 4,
                        [_span("short tail", right_x0, min(right_x0 + 80.0, self.WIDTH), y0)]))
        for bi, x0 in enumerate([48.0] * 4 + [306.0] * 4):
            block_x0[bi] = x0
        return raw, block_x0

    def _fragmented_three_column_page(self):
        """``Blackwood 1998`` 形态：每词一个 block，block 直方图完全无峰。"""
        raw, block_x0, col_starts = [], {}, [48.0, 234.0, 414.0]
        index = 0
        for start in col_starts:
            for row in range(20):
                y0 = 70.0 + row * 11.0
                for word in range(5):
                    x0 = start + word * 9.0
                    raw.append((index, [_span("w%d" % word, x0, x0 + 8.0, y0)]))
                    index += 1
        for bi in range(index):
            block_x0[bi] = raw[bi][1][0]["bbox"][0]
        return raw, block_x0

    @staticmethod
    def _span_x0(raw):
        return [span["bbox"][0] for _bi, spans in raw for span in spans]

    def test_clean_two_column_page_is_not_mis_detected_as_three(self):
        raw, block_x0 = self._clean_two_column_page()
        span_x0 = self._span_x0(raw)
        segments = pdf_text._row_segment_starts(raw)
        self.assertFalse(pdf_text._row_fragmented(raw, segments=segments),
                         "正常双栏页不得被判成碎词排版")
        # 回归证明：同行连段样本确实会给出 3 个峰（这正是 V2.8.0 的病根）。
        self.assertEqual([round(x) for x in pdf_text._column_edges(segments, self.WIDTH)],
                         [48, 306, 432])
        edges = pdf_text._page_edges(raw, block_x0, span_x0, self.WIDTH)
        self.assertEqual([round(x) for x in edges], [48, 306],
                         "block_x0 优先：右对齐短行不得催生第 3 栏")

    def test_fragmented_page_still_resolves_three_columns(self):
        raw, block_x0 = self._fragmented_three_column_page()
        span_x0 = self._span_x0(raw)
        self.assertEqual(pdf_text._column_edges(block_x0.values(), self.WIDTH), [],
                         "碎词页的 block 直方图必须无峰，否则回退逻辑不会被触发")
        edges = pdf_text._page_edges(raw, block_x0, span_x0, self.WIDTH)
        self.assertEqual([round(x) for x in edges], [48, 234, 414],
                         "碎词页仍须切出 3 栏（Grigliatti 1972 / Blackwood 1998）")


# --------------------------------------------------------------------------- #
# 7. V2.8.2 按行加权 block_x0 + 紧凑悬挂缩进阈值
# --------------------------------------------------------------------------- #
class WeightedBlockSamplingTests(unittest.TestCase):
    """`_page_edges` 必须按「行」投票，而不是按「block」投票。"""

    WIDTH = 595.0

    def _giant_third_column_page(self):
        """``Blackwood 1998`` p5 形态：第 3 栏 70 行被 PyMuPDF 合并成**单个 block**。

        全页只有 10 个 block，按「每 block 1 票」统计时第 3 栏仅 1 票，低于
        ``floor = max(2, 10*0.10)`` 被直接丢弃，只切出 ``[48, 222]``。
        """
        raw, block_x0 = [], {}

        def add(bi, x0, x1, count, top):
            for row in range(count):
                y0 = top + row * 11.0
                raw.append((bi, [_span("body text %d" % row, x0, x1, y0)]))
            block_x0[bi] = x0

        add(0, 48.0, 200.0, 1, 30.0)                 # 题名
        add(1, 48.0, 200.0, 1, 42.0)                 # 页眉
        add(2, 48.0, 200.0, 8, 60.0)                 # 第 1 栏
        add(3, 48.0, 200.0, 8, 148.0)
        add(4, 222.0, 370.0, 10, 60.0)               # 第 2 栏
        add(5, 222.0, 370.0, 10, 170.0)
        add(6, 222.0, 370.0, 10, 280.0)
        add(7, 402.0, 550.0, 70, 60.0)               # 第 3 栏：70 行 1 个 block
        add(8, 48.0, 200.0, 1, 850.0)                # 页脚
        add(9, 222.0, 370.0, 1, 850.0)
        return raw, block_x0

    def _hanging_indent_three_column_page(self):
        """``Moore 2003`` 形态：每条 1 行齐边 + 3 行 8pt 悬挂缩进。"""
        raw, block_x0 = [], {}
        bi = 0
        for start in (42.0, 216.0, 390.0):
            for entry in range(5):
                top = 60.0 + entry * 52.0
                raw.append((bi, [_span("first line of entry %d" % entry,
                                      start, start + 170.0, top)]))
                for cont in range(3):
                    raw.append((bi, [_span("continuation %d" % cont,
                                          start + 8.0, start + 170.0,
                                          top + 11.0 * (cont + 1))]))
                block_x0[bi] = start
                bi += 1
        return raw, block_x0

    @staticmethod
    def _span_x0(raw):
        return [span["bbox"][0] for _bi, spans in raw for span in spans]

    def test_row_weighted_block_sampling(self):
        # --- 单块 70 行的第 3 栏必须被检出 -------------------------------
        raw, block_x0 = self._giant_third_column_page()
        self.assertEqual(len(block_x0), 10, "该页必须只有 10 个 block")
        self.assertEqual([round(x) for x in pdf_text._column_edges(block_x0.values(),
                                                                  self.WIDTH)],
                         [48, 222],
                         "回归证明：按 block 投票时第 3 栏票数不足被漏检")
        edges = pdf_text._page_edges(raw, block_x0, self._span_x0(raw), self.WIDTH)
        self.assertEqual([round(x) for x in edges], [48, 222, 402],
                         "按行加权后单块 70 行与 70 个独立 block 等价，第 3 栏必须切出")

        # --- 悬挂缩进页不得漂移到缩进峰 ---------------------------------
        raw, block_x0 = self._hanging_indent_three_column_page()
        segments = pdf_text._row_segment_starts(raw)
        flush = sum(1 for x in segments if abs(x - 42.0) < 3.0)
        indented = sum(1 for x in segments if abs(x - 50.0) < 3.0)
        self.assertGreater(indented, flush,
                           "同行连段样本里缩进行本来就多于齐边行（这正是漂移诱因）")
        edges = pdf_text._page_edges(raw, block_x0, self._span_x0(raw), self.WIDTH)
        self.assertEqual([round(x) for x in edges], [42, 216, 390],
                         "按行加权的 block_x0 必须锚在齐边（42/216/390），不得漂到缩进峰")


class CompactIndentSplitTests(unittest.TestCase):
    """`split_entries` 的悬挂缩进判据：限定带宽 + 0.20 门槛。"""

    @staticmethod
    def _line(index, x0, width=300.0, col=0):
        return pdf_text.Line(page=0, block=index, x0=x0, y0=60.0 + index * 12.0,
                             x1=x0 + width, y1=60.0 + index * 12.0 + 9.0,
                             size=9.0, col=col,
                             text="Author A%d. A cited reference title. J Test 12, 100-110 pp."
                                  % index)

    def test_compact_hanging_indent_without_far_right_noise_false_positive(self):
        """31.9% 的 8pt 悬挂缩进要逐条切分；margin+120 的远右噪声不得误触发。"""
        lines = []
        for index in range(34):                      # 34 条单行引文
            lines.append(self._line(index, 48.0))
        for index in range(34, 64):                  # 30 条双行引文（首行齐边 + 续行缩进）
            lines.append(self._line(index * 2, 48.0))
            lines.append(self._line(index * 2 + 1, 56.0))
        self.assertEqual(len(lines), 94)
        indented = sum(1 for ln in lines if ln.x0 == 56.0)
        self.assertAlmostEqual(indented / len(lines), 0.319, places=3,
                               msg="必须复现 Hong 1995 的 30/94=31.9%（低于旧的 0.35 门槛）")
        entries = pdf_refs.split_entries(lines)
        self.assertEqual(len(entries), 64,
                         "31.9% 的 8pt 悬挂缩进必须逐条切分；旧门槛会粘成 1 团")

        # --- 齐左排版 + 25% 远右噪声（margin+120）不得误触发 ---------------
        noisy = []
        for index in range(100):
            x0 = 168.0 if index % 4 == 3 else 48.0     # 每 4 行一处远右噪声
            noisy.append(self._line(index, x0))
        noise = sum(1 for ln in noisy if ln.x0 == 168.0)
        self.assertEqual(noise, 25, "远右噪声必须占 25%（高于新门槛 0.20）")
        entries = pdf_refs.split_entries(noisy)
        self.assertEqual(len(entries), 1,
                         "margin+120 落在 45pt 合理缩进带之外，不得计入 indented；"
                         "一旦误触发 use_indent_only，75 行齐左正文会被切成 75 条")


if __name__ == "__main__":
    unittest.main()
