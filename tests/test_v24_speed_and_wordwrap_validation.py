"""V2.4-T1：阶段二 10× 提速 + Elsevier 逐词换行标题修复。

覆盖四件事：

1. 多源并行扇出（``SourceChain.collect_candidates``）与串行限流兼容；
2. ``batch_prefetch_openalex`` 一次请求问一批 DOI（Key 只走 Authorization 头）；
3. 快车道短路 + 滑窗预取 + 精确暂停边界；
4. 逐词换行排版 PDF 的标题匹配（Milligan 2016 现场）。

全部 HTTP 只连测试自己起的 ``127.0.0.1`` 服务；没有任何真实外网请求。
"""

import os
import sys
import tempfile
import threading
import time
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

from litman.acquisition.builtin_sources.openalex_content import (  # noqa: E402
    batch_prefetch_openalex,
)
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    HttpTransport,
    SourceChain,
    SourceResult,
)
from litman.db import Database  # noqa: E402
from litman.discovery import BibRecord, doi_storage  # noqa: E402
from litman.discovery import pdf_grobid  # noqa: E402
from litman.pipeline import execute_bib_records  # noqa: E402
from litman.portable import PortableConfig, PortableError, init_portable_root  # noqa: E402
from litman.validation.identity import (  # noqa: E402
    WorkTarget,
    classify_identity,
    title_similarity,
)

try:  # 复用 v2.3.1 的本地服务夹具，避免再造一套
    from tests.test_v231_openalex_content_and_landing import (  # noqa: E402
        LocalServer,
        header_of,
        json_route,
        make_pdf,
    )
except ImportError:  # pragma: no cover - 直接以 tests 为顶层目录运行时
    from test_v231_openalex_content_and_landing import (  # type: ignore  # noqa: E402
        LocalServer,
        header_of,
        json_route,
        make_pdf,
    )

DOI_ALPHA = "10.1234/alpha"
TITLE_ALPHA = "Chromatin assembly pathways in dividing cells"
KEY = "OPENALEX-SECRET-KEY"


# --------------------------------------------------------------------------- #
# 1. 并行扇出
# --------------------------------------------------------------------------- #
class _Meter:
    """记录同时在跑的适配器数量（并行度实证）。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.order = []

    def enter(self, name):
        with self.lock:
            self.active += 1
            self.peak = max(self.peak, self.active)
            self.order.append(name)

    def leave(self):
        with self.lock:
            self.active -= 1


class _SleepySource:
    """睡一小会儿再返回一个候选的假来源。"""

    def __init__(self, name, meter, *, delay=0.25, url=None):
        self.name = name
        self.enabled = True
        self._meter = meter
        self._delay = delay
        self._url = url or ("https://e.test/%s.pdf" % name)

    def fetch(self, *, doi, target="A", batch_id=None, item_id="0", **kwargs):
        self._meter.enter(self.name)
        try:
            time.sleep(self._delay)
        finally:
            self._meter.leave()
        return SourceResult(self.name, "CANDIDATES",
                            [Candidate(self.name, self._url, doi=doi, note="repo_pdf")])


class ParallelFanOutTests(unittest.TestCase):
    def _chain(self, meter, count=4, *, delay=0.25, min_interval=0.0):
        adapters = [_SleepySource("src%d" % index, meter, delay=delay)
                    for index in range(count)]
        config = PortableConfig(source_order=[adapter.name for adapter in adapters])
        return SourceChain(adapters, config, sleep=lambda _s: None,
                           min_interval_seconds=min_interval)

    def test_four_sources_run_concurrently(self):
        meter = _Meter()
        chain = self._chain(meter)
        started = time.monotonic()
        candidates, trail = chain.collect_candidates(DOI_ALPHA, item_id="1")
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 0.65, "4 个 0.25s 的源必须并行完成（串行会 >= 1.0s）")
        self.assertGreater(meter.peak, 1, "实际没有并发")
        self.assertEqual(len(candidates), 4)
        self.assertEqual([row["source"] for row in trail], ["src0", "src1", "src2", "src3"])

    def test_candidate_order_is_deterministic(self):
        meter = _Meter()
        chain = self._chain(meter, delay=0.0)
        first = [c.url for c in chain.collect_candidates(DOI_ALPHA, item_id="1")[0]]
        second = [c.url for c in chain.collect_candidates(DOI_ALPHA, item_id="1")[0]]
        self.assertEqual(first, second, "并行收集必须保持链顺序，不能按完成先后")
        self.assertEqual(first, ["https://e.test/src%d.pdf" % index for index in range(4)])

    def test_throttled_chain_stays_serial(self):
        meter = _Meter()
        chain = self._chain(meter, delay=0.02, min_interval=0.01)
        chain.collect_candidates(DOI_ALPHA, item_id="1")
        self.assertEqual(meter.peak, 1, "min_interval > 0 时必须串行（限流语义优先）")

    def test_skip_sources_marks_trail_and_skips_requests(self):
        meter = _Meter()
        chain = self._chain(meter, delay=0.0)
        candidates, trail = chain.collect_candidates(
            DOI_ALPHA, item_id="1", skip_sources={"src0", "src2"})
        self.assertEqual([c.source for c in candidates], ["src1", "src3"])
        codes = {row["source"]: row["code"] for row in trail}
        self.assertEqual(codes["src0"], "SKIPPED_PREFETCHED")
        self.assertEqual(codes["src2"], "SKIPPED_PREFETCHED")
        self.assertNotIn("src0", meter.order)

    def test_single_source_error_does_not_break_others(self):
        class _Boom:
            name = "boom"
            enabled = True

            def fetch(self, **kwargs):  # noqa: ARG002
                raise RuntimeError("boom")

        meter = _Meter()
        ok = _SleepySource("ok", meter, delay=0.0)
        chain = SourceChain([_Boom(), ok], PortableConfig(source_order=["boom", "ok"]),
                            sleep=lambda _s: None, min_interval_seconds=0)
        candidates, trail = chain.collect_candidates(DOI_ALPHA, item_id="1")
        self.assertEqual([c.source for c in candidates], ["ok"])
        self.assertEqual({row["source"]: row["code"] for row in trail}["boom"], "SOURCE_ERROR")


# --------------------------------------------------------------------------- #
# 2. OpenAlex 批量预取
# --------------------------------------------------------------------------- #
class BatchPrefetchTests(unittest.TestCase):
    def test_one_request_per_fifty_dois(self):
        dois = ["10.1234/d%d" % index for index in range(5)]
        results = [
            {"doi": "https://doi.org/" + dois[0], "has_content": {"pdf": True},
             "content_urls": {"pdf": "https://content.openalex.org/w1.pdf"}},
            {"doi": "https://doi.org/" + dois[1],
             "best_oa_location": {"pdf_url": "https://repo.test/b.pdf"},
             "locations": [{"landing_page_url": "https://repo.test/b"}]},
            {"doi": "https://doi.org/10.9999/not-requested",
             "has_content": {"pdf": True},
             "content_urls": {"pdf": "https://content.openalex.org/evil.pdf"}},
        ]
        with LocalServer({"/works": json_route({"results": results})}) as server:
            cache = batch_prefetch_openalex(dois, HttpTransport(timeout=5),
                                            api_key=KEY, base_url=server.base)
            self.assertEqual(len(server.requests), 1, "5 个 DOI 只该发 1 次请求")
            sent = server.requests[0]

        self.assertEqual(header_of(sent["headers"], "Authorization"), "Bearer " + KEY)
        self.assertNotIn(KEY, sent["path"], "Key 绝不能进 URL")
        self.assertIn("filter=doi:", sent["path"])

        fast = cache[dois[0]]["fast_candidates"]
        self.assertEqual([c.url for c in fast], ["https://content.openalex.org/w1.pdf"])
        self.assertEqual(fast[0].note, "openalex_content_pdf")
        fallback = cache[dois[1]]["fallback_candidates"]
        self.assertEqual(fallback[0].url, "https://repo.test/b.pdf")
        self.assertEqual(fallback[0].note, "oa_pdf")
        self.assertNotIn("10.9999/not-requested", cache, "不匹配集合的 DOI 一律不采信")

    def test_without_key_no_fast_candidates(self):
        payload = {"results": [{"doi": "https://doi.org/" + DOI_ALPHA,
                                "has_content": {"pdf": True},
                                "content_urls": {"pdf": "https://content.openalex.org/a.pdf"}}]}
        with LocalServer({"/works": json_route(payload)}) as server:
            cache = batch_prefetch_openalex([DOI_ALPHA], HttpTransport(timeout=5),
                                            api_key="", base_url=server.base)
            sent = server.requests[0]
        self.assertEqual(header_of(sent["headers"], "Authorization"), "")
        self.assertEqual(cache[DOI_ALPHA]["fast_candidates"], [])

    def test_broken_endpoint_degrades_silently(self):
        cache = batch_prefetch_openalex(["10.1234/x"], HttpTransport(timeout=2),
                                        api_key=KEY, base_url="http://127.0.0.1:1")
        self.assertEqual(cache, {}, "批量失败必须安静返回空，由单条回退链兜底")

    def test_empty_input_is_zero_request(self):
        with LocalServer({}) as server:
            cache = batch_prefetch_openalex([], HttpTransport(timeout=5), base_url=server.base)
            self.assertEqual(cache, {})
            self.assertEqual(server.requests, [])


# --------------------------------------------------------------------------- #
# 3. 快车道短路 / 滑窗预取 / 暂停边界
# --------------------------------------------------------------------------- #
class _CountingSource:
    """记录被问过的 DOI，返回指向本地服务的 PDF。"""

    def __init__(self, name, base, *, enabled=True):
        self.name = name
        self.enabled = enabled
        self.base = base
        self.calls = []

    def fetch(self, *, doi, target="A", batch_id=None, item_id="0", **kwargs):
        self.calls.append(doi)
        slug = doi.replace("/", "-")
        return SourceResult(self.name, "CANDIDATES",
                            [Candidate(self.name, "%s/%s.pdf" % (self.base, slug),
                                       doi=doi, note="repo_pdf")])


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class FastPathPipelineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.paths = init_portable_root(self.root)
        self.lib = self.base / "lib-a"
        self.lib.mkdir(parents=True, exist_ok=True)
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))

        grobid_patch = mock.patch.object(pdf_grobid, "is_alive", return_value=False)
        grobid_patch.start()
        self.addCleanup(grobid_patch.stop)

        self.db = Database(self.paths.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.lib))

    def _record(self, doi=DOI_ALPHA):
        return BibRecord(doi=doi, title=TITLE_ALPHA, first_author_family="Smith",
                         year=2020, confirmation_status="confirmed", tier="A")

    def _pdf_lines(self, doi):
        return ["doi:%s" % doi, "Smith Wei", "2020", TITLE_ALPHA]

    def test_fast_path_archives_without_asking_other_sources(self):
        pdf = make_pdf(self.base / "p.pdf", self._pdf_lines(DOI_ALPHA))
        payload = {"results": [{"doi": "https://doi.org/" + DOI_ALPHA,
                                "has_content": {"pdf": True},
                                "content_urls": {"pdf": None}}]}
        with LocalServer({}) as server:
            payload["results"][0]["content_urls"]["pdf"] = server.base + "/content.pdf"
            server.server.cfg["routes"].update({
                "/works": json_route(payload),
                "/content.pdf": (200, "application/pdf", pdf.read_bytes()),
            })
            stub = _CountingSource("europepmc", server.base)
            from litman.acquisition.builtin_sources.openalex_content import (
                OpenAlexContentAdapter,
            )
            content = OpenAlexContentAdapter(HttpTransport(timeout=5), base_url=server.base,
                                             api_key=KEY)
            chain = SourceChain([content, stub],
                                PortableConfig(source_order=["openalex_content", "europepmc"]),
                                sleep=lambda _s: None, min_interval_seconds=0)
            chain.allow_prefetch = True
            result = execute_bib_records(self.db, self.paths, PortableConfig(),
                                         "lib-a", [self._record()],
                                         source_chain=chain, allow_network=True)
            works_hits = server.hits("/works")

        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(result.counts["failed"], 0)
        self.assertEqual(stub.calls, [], "快车道命中时其余源必须一次都不问")
        self.assertEqual(works_hits, 1, "只该有一次批量预取")
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 1)

    def test_fast_path_404_falls_back_to_other_sources(self):
        pdf = make_pdf(self.base / "q.pdf", self._pdf_lines(DOI_ALPHA))
        slug = DOI_ALPHA.replace("/", "-")
        with LocalServer({}) as server:
            payload = {"results": [{"doi": "https://doi.org/" + DOI_ALPHA,
                                    "has_content": {"pdf": True},
                                    "content_urls": {"pdf": server.base + "/missing.pdf"}}]}
            server.server.cfg["routes"].update({
                "/works": json_route(payload),
                "/missing.pdf": (404, "text/plain", b"nope"),
                "/%s.pdf" % slug: (200, "application/pdf", pdf.read_bytes()),
            })
            stub = _CountingSource("europepmc", server.base)
            from litman.acquisition.builtin_sources.openalex_content import (
                OpenAlexContentAdapter,
            )
            content = OpenAlexContentAdapter(HttpTransport(timeout=5), base_url=server.base,
                                             api_key=KEY)
            chain = SourceChain([content, stub],
                                PortableConfig(source_order=["openalex_content", "europepmc"]),
                                sleep=lambda _s: None, min_interval_seconds=0)
            chain.allow_prefetch = True
            result = execute_bib_records(self.db, self.paths, PortableConfig(),
                                         "lib-a", [self._record()],
                                         source_chain=chain, allow_network=True)

        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(stub.calls, [DOI_ALPHA], "快车道落空后必须无缝回退其余源")

    def test_sliding_window_prefetch_and_pause_boundary(self):
        dois = ["10.1234/w%d" % index for index in range(6)]
        routes = {}
        for doi in dois:
            slug = doi.replace("/", "-")
            pdf = make_pdf(self.base / (slug + ".pdf"), self._pdf_lines(doi))
            routes["/%s.pdf" % slug] = (200, "application/pdf", pdf.read_bytes())

        with LocalServer(routes) as server:
            stub = _CountingSource("europepmc", server.base)
            chain = SourceChain([stub], PortableConfig(source_order=["europepmc"]),
                                sleep=lambda _s: None, min_interval_seconds=0)
            chain.allow_prefetch = True
            processed = {"count": 0}

            def should_stop():
                # 第 2 条开始前暂停：前两条处理完，余下 4 条留给下一次
                return processed["count"] >= 2

            def on_progress(event):
                if event["stage"] not in ("RUNNING",):
                    processed["count"] += 1

            result = execute_bib_records(
                self.db, self.paths, PortableConfig(prefetch_concurrency=2), "lib-a",
                [self._record(doi) for doi in dois], source_chain=chain,
                allow_network=True, should_stop=should_stop, on_progress=on_progress)

        self.assertEqual(result.stage, "PAUSED")
        self.assertEqual(result.counts["remaining"], 4)
        self.assertEqual(result.counts["archived_new"], 2)
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 2, "暂停不得留下半个文件")
        self.assertEqual(list(self.lib.rglob("*.part")), [])
        self.assertGreaterEqual(len(stub.calls), 3,
                                "滑窗必须提前预取（第 3 条已在后台问过）")

    def test_prefetch_concurrency_one_stays_synchronous(self):
        pdf = make_pdf(self.base / "s.pdf", self._pdf_lines(DOI_ALPHA))
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/%s.pdf" % DOI_ALPHA.replace("/", "-"):
                    (200, "application/pdf", pdf.read_bytes())})
            stub = _CountingSource("europepmc", server.base)
            chain = SourceChain([stub], PortableConfig(source_order=["europepmc"]),
                                sleep=lambda _s: None, min_interval_seconds=0)
            chain.allow_prefetch = True
            result = execute_bib_records(self.db, self.paths,
                                         PortableConfig(prefetch_concurrency=1), "lib-a",
                                         [self._record()], source_chain=chain,
                                         allow_network=True)
        self.assertEqual(result.counts["archived_new"], 1, result.items)


# --------------------------------------------------------------------------- #
# 4. Elsevier 逐词换行标题
# --------------------------------------------------------------------------- #
TITLE_MILLIGAN = ("Winners and losers in a long-term study of grassland "
                  "biodiversity under nutrient enrichment")


def word_wrapped_page(title: str, *, tail: str = "Milligan P\n2016\nEcological Indicators"):
    """模拟 Elsevier 首页：每个词独占一行（PyMuPDF 提取出来就是这样）。"""
    return "\n".join(list(title.split(" ")) + tail.split("\n"))


class WordWrappedTitleTests(unittest.TestCase):
    def test_word_wrapped_title_scores_one(self):
        target = WorkTarget(doi="10.1016/j.ecolind.2015.10.053", title=TITLE_MILLIGAN,
                            first_author_family="Milligan", year=2016)
        result = classify_identity({}, word_wrapped_page(TITLE_MILLIGAN), target)
        self.assertEqual(result.evidence["fields"]["title_similarity"], 1.0)
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")

    def test_near_miss_title_still_rejected(self):
        longer = TITLE_MILLIGAN + " and its implications for management"
        target = WorkTarget(title=longer, first_author_family="Blowes", year=2016)
        result = classify_identity({}, word_wrapped_page(TITLE_MILLIGAN), target)
        self.assertLess(result.evidence["fields"]["title_similarity"], 0.85)
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE")

    def test_words_not_lines_still_win(self):
        """普通单行标题不受影响（回归护栏）。"""
        self.assertEqual(title_similarity(TITLE_MILLIGAN, TITLE_MILLIGAN), 1.0)


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class WordWrappedPdfPipelineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib-a"
        self.lib.mkdir(parents=True, exist_ok=True)
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))
        grobid_patch = mock.patch.object(pdf_grobid, "is_alive", return_value=False)
        grobid_patch.start()
        self.addCleanup(grobid_patch.stop)
        self.db = Database(self.paths.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.lib))

    def test_word_per_line_pdf_archives(self):
        doi = "10.1016/j.ecolind.2015.10.053"
        slug = doi.replace("/", "-")
        lines = list(TITLE_MILLIGAN.split(" ")) + ["Milligan P", "2016", doi]
        pdf = make_pdf(self.base / "milligan.pdf", lines)
        with LocalServer({"/%s.pdf" % slug: (200, "application/pdf", pdf.read_bytes())}) as server:
            stub = _CountingSource("europepmc", server.base)
            chain = SourceChain([stub], PortableConfig(source_order=["europepmc"]),
                                sleep=lambda _s: None, min_interval_seconds=0)
            record = BibRecord(doi=doi, title=TITLE_MILLIGAN,
                               first_author_family="Milligan", year=2016,
                               confirmation_status="confirmed", tier="A")
            result = execute_bib_records(self.db, self.paths, PortableConfig(), "lib-a",
                                         [record], source_chain=chain, allow_network=True)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(result.counts["review"], 0)
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 1)


# --------------------------------------------------------------------------- #
# 5. 配置项 prefetch_concurrency
# --------------------------------------------------------------------------- #
class PrefetchConcurrencyConfigTests(unittest.TestCase):
    def test_default_is_four(self):
        self.assertEqual(PortableConfig().prefetch_concurrency, 4)
        self.assertEqual(PortableConfig.from_dict({}).prefetch_concurrency, 4)

    def test_round_trip(self):
        config = PortableConfig(prefetch_concurrency=6)
        self.assertEqual(config.to_dict()["prefetch_concurrency"], 6)
        self.assertEqual(PortableConfig.from_dict(config.to_dict()).prefetch_concurrency, 6)

    def test_out_of_range_is_rejected(self):
        for bad in (0, 9, -1, "x", None, True):
            with self.assertRaises(PortableError):
                PortableConfig(prefetch_concurrency=bad)

    def test_old_settings_json_still_loads(self):
        legacy = {"temp_max_bytes": 104857600, "workflow_mode": "two-stage"}
        self.assertEqual(PortableConfig.from_dict(legacy).prefetch_concurrency, 4)


# --------------------------------------------------------------------------- #
# 6. TUI：查源并发度可保存，且不会顺手清掉来源开关
# --------------------------------------------------------------------------- #
try:
    from textual.widgets import Input as _TInput  # noqa: F401
    HAS_TEXTUAL = True
except ImportError:  # pragma: no cover
    HAS_TEXTUAL = False


@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class SettingsPrefetchConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))

    async def test_saves_concurrency_and_keeps_source_switches(self):
        from litman.portable import load_config
        from litman.tui.app import LitmanApp

        with mock.patch("litman.discovery.pdf_grobid.is_alive", return_value=False):
            app = LitmanApp(self.root)
            async with app.run_test() as pilot:
                await pilot.pause()
                app.action_tab("pane-settings")
                await pilot.pause()
                view = app.query_one("#pane-settings-view")

                app.config.disabled_sources = ["bhl"]
                app.config.enabled_custom_sources = ["my_repo"]
                view.query_one("#prefetch-concurrency-input").value = "6"
                ok, message = view.apply_settings()
                self.assertTrue(ok, message)
                self.assertEqual(app.config.prefetch_concurrency, 6)
                self.assertEqual(app.config.disabled_sources, ["bhl"])
                self.assertEqual(app.config.enabled_custom_sources, ["my_repo"])
                self.assertEqual(load_config(app.paths).prefetch_concurrency, 6)

                # 越界值必须被拒绝，且不写坏已有配置
                view.query_one("#prefetch-concurrency-input").value = "9"
                ok, message = view.apply_settings()
                self.assertFalse(ok)
                self.assertIn("E_CONFIG_PREFETCH_CONCURRENCY", message)
                self.assertEqual(app.config.prefetch_concurrency, 6)
                await pilot.press("q")


if __name__ == "__main__":
    unittest.main()
