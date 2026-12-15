"""Wave 48A：Stage-2 临时空间、OpenAlex 滑窗预取、L2 断路与按源短路。

全部离线：HTTP 只连测试自己起的 ``127.0.0.1`` 服务；不读任何真实用户目录，
不写 Zotero，不触碰 ``ui/``。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.acquisition import shadow_scihub as shadow  # noqa: E402
from litman.acquisition.builtin_sources.openalex_content import (  # noqa: E402
    OpenAlexContentAdapter,
    batch_prefetch_openalex,
)
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    HttpTransport,
    LastResortShadowAdapter,
    SourceChain,
    SourceResult,
)
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery import BibRecord, doi_storage, pdf_grobid  # noqa: E402
from litman.pipeline import execute_bib_records, orchestrator  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.server import pipeline_manager  # noqa: E402
from litman.server.auth import AccessGuard  # noqa: E402

try:
    from tests.test_v231_openalex_content_and_landing import LocalServer, make_pdf
except ImportError:  # pragma: no cover - 以 tests 为顶层目录运行时
    from test_v231_openalex_content_and_landing import LocalServer, make_pdf  # type: ignore

DOI_ALPHA = "10.1234/alpha"
TITLE_ALPHA = "Chromatin assembly pathways in dividing cells"
KEY = "OPENALEX-SECRET-KEY"
REQUIRES_PDF = unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")


def _age_slot_meta(slot, *, hours: float) -> None:
    stamp = datetime.now(timezone.utc) - timedelta(hours=hours)
    slot.meta["created_at"] = stamp.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    slot.save_meta()


# --------------------------------------------------------------------------- #
# 1. TempWorkspace：僵尸 active 回收 + 空闲清理
# --------------------------------------------------------------------------- #
class TempWorkspaceReclaimAndPurgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.config = replace(PortableConfig(), temp_max_bytes=1024 * 1024)

    def _ws(self):
        return TempWorkspace(self.paths, self.config)

    def _active(self, ws, *, job_id, item_id, payload=b"x" * 10):
        slot = ws.allocate(job_id=job_id, item_id=item_id, source="openalex")
        slot.path.write_bytes(payload)
        return slot

    def _idle(self, ws, *, job_id, item_id, payload=b"x" * 10):
        slot = self._active(ws, job_id=job_id, item_id=item_id, payload=payload)
        ws.release(slot)
        return slot

    def test_reclaim_stale_active_covers_cross_job_and_expired_only(self):
        ws = self._ws()
        keep = self._active(ws, job_id=7, item_id=1, payload=b"k" * 10)
        other_job = self._active(ws, job_id=6, item_id=2, payload=b"o" * 20)
        expired_same_job = self._active(ws, job_id=7, item_id=3, payload=b"e" * 30)
        _age_slot_meta(expired_same_job, hours=2)

        held_src = self._idle(ws, job_id=7, item_id=4, payload=b"h" * 40)
        held = ws.hold_for_review(held_src.path, job_id=9)
        self.assertIsNotNone(held)
        plans_dir = ws.root / "ui_plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan_file = plans_dir / "p.json"
        plan_file.write_text("{}", encoding="utf-8")

        report = ws.reclaim_stale_active(active_job_id=7)
        self.assertEqual(report, {"reclaimed": 2, "reclaimed_bytes": 50})
        self.assertTrue(keep.path.exists())
        self.assertTrue(json.loads(keep.meta_path.read_text(encoding="utf-8"))["active"])
        for slot in (other_job, expired_same_job):
            meta = json.loads(slot.meta_path.read_text(encoding="utf-8"))
            self.assertIs(meta["active"], False)
            self.assertTrue(meta.get("released_at"))
            self.assertTrue(slot.path.exists(), "回收只标空闲，不直接删文件")
        self.assertTrue(Path(held).is_file(), "review_hold/ 绝不参与回收")
        self.assertTrue(plan_file.is_file(), "ui_plans/ 绝不参与回收")

    def test_reclaim_without_job_id_only_reclaims_expired_active(self):
        ws = self._ws()
        fresh = self._active(ws, job_id=5, item_id=1, payload=b"a" * 5)
        old = self._active(ws, job_id=5, item_id=2, payload=b"b" * 6)
        _age_slot_meta(old, hours=2)
        report = ws.reclaim_stale_active(max_age_seconds=3600)
        self.assertEqual(report, {"reclaimed": 1, "reclaimed_bytes": 6})
        self.assertTrue(json.loads(fresh.meta_path.read_text(encoding="utf-8"))["active"])
        self.assertIs(json.loads(old.meta_path.read_text(encoding="utf-8"))["active"], False)

    def test_purge_idle_removes_all_idle_but_never_active_or_hold_or_ui_plans(self):
        ws = self._ws()
        idle_a = self._idle(ws, job_id=1, item_id=1, payload=b"a" * 100)
        idle_b = self._idle(ws, job_id=1, item_id=2, payload=b"b" * 50)
        active = self._active(ws, job_id=1, item_id=3, payload=b"c" * 70)
        held_src = self._idle(ws, job_id=1, item_id=4, payload=b"d" * 80)
        held = ws.hold_for_review(held_src.path)
        plans_dir = ws.root / "ui_plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan_file = plans_dir / "keep.json"
        plan_file.write_text("{}", encoding="utf-8")

        report = ws.purge_idle()
        self.assertEqual(report["removed_count"], 2)
        self.assertEqual(report["freed_bytes"], 150)
        self.assertEqual(report["usage_bytes"], 70)
        self.assertEqual(report["quota_bytes"], self.config.temp_max_bytes)
        self.assertFalse(idle_a.path.exists())
        self.assertFalse(idle_a.meta_path.exists())
        self.assertFalse(idle_b.path.exists())
        self.assertTrue(active.path.exists())
        self.assertTrue(Path(held).is_file(), "review_hold/ 待核实文件绝不能被清")
        self.assertTrue(plan_file.is_file(), "ui_plans/ 绝不能碰")


# --------------------------------------------------------------------------- #
# 2. 归档后自动清理 temp/ 顶层 .part + .meta.json
# --------------------------------------------------------------------------- #
class _FixedSource:
    enabled = True

    def __init__(self, name: str, url: str) -> None:
        self.name = name
        self.url = url

    def fetch(self, doi="", **kwargs):  # noqa: ARG002
        return SourceResult(self.name, "CANDIDATES",
                            [Candidate(self.name, self.url, doi=doi, note="oa_pdf")])


class _FailingSource:
    enabled = True

    def __init__(self, name: str, code: str) -> None:
        self.name = name
        self.code = code

    def fetch(self, **kwargs):  # noqa: ARG002
        return SourceResult(self.name, self.code, [], self.code)


class _TransportMixin:
    def _transport(self, timeout: float = 5.0):
        transport = HttpTransport(timeout=timeout)
        pool = getattr(transport, "_keepalive", None)
        if pool is not None and hasattr(pool, "close"):
            self.addCleanup(pool.close)
        return transport


@REQUIRES_PDF
class ArchiveTempCleanupTests(_TransportMixin, unittest.TestCase):
    def setUp(self) -> None:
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

    def _record(self, doi=DOI_ALPHA):
        return BibRecord(doi=doi, title=TITLE_ALPHA, first_author_family="Smith",
                         year=2020, confirmation_status="confirmed", tier="A")

    def _pdf(self, doi=DOI_ALPHA):
        return make_pdf(self.base / ("p-%s.pdf" % doi.replace("/", "-")),
                        ["doi:%s" % doi, "Smith Wei", "2020", TITLE_ALPHA]).read_bytes()

    def _run(self, routes, *, allow_prefetch: bool):
        with LocalServer(routes) as server:
            stub = _FixedSource("europepmc", server.base + "/l1.pdf")
            chain = SourceChain([stub], PortableConfig(source_order=["europepmc"]),
                                sleep=lambda _s: None, min_interval_seconds=0)
            if allow_prefetch:
                chain.allow_prefetch = True
            result = execute_bib_records(
                self.db, self.paths, PortableConfig(), "lib-a", [self._record()],
                source_chain=chain, allow_network=True)
        return result

    def test_sync_archive_deletes_temp_part_and_meta(self):
        result = self._run({"/l1.pdf": (200, "application/pdf", self._pdf())},
                           allow_prefetch=False)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(list(self.paths.temp.glob("*.part*")), [],
                         "归档成功后 temp/ 顶层不得残留 .part / .meta.json")
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 1)

    def test_isolated_archive_deletes_temp_part_and_meta(self):
        result = self._run({"/l1.pdf": (200, "application/pdf", self._pdf())},
                           allow_prefetch=True)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(list(self.paths.temp.glob("*.part*")), [],
                         "并发隔离路径归档成功后也必须清掉临时槽位")
        status = TempWorkspace(self.paths, PortableConfig()).status()
        self.assertEqual(status["usage_bytes"], 0)

    def test_need_review_still_moves_into_review_hold(self):
        wrong = make_pdf(self.base / "wrong.pdf",
                         ["doi:10.9999/not-alpha", "Smith Wei", "2020", TITLE_ALPHA]).read_bytes()
        result = self._run({"/l1.pdf": (200, "application/pdf", wrong)},
                           allow_prefetch=False)
        self.assertEqual(result.counts["archived_new"], 0)
        held = list((self.paths.temp / "review_hold").glob("*.part"))
        self.assertEqual(len(held), 1, "NEED_REVIEW 必须原地保留到 review_hold/")
        self.assertEqual(list(self.paths.temp.glob("*.part")), [],
                         "顶层临时槽位已移走，不得留原位")

    def test_orphan_active_slot_is_reclaimed_when_new_job_runs(self):
        old_ws = TempWorkspace(self.paths, PortableConfig())
        orphan = old_ws.allocate(job_id=999, item_id=1, source="openalex")
        orphan.path.write_bytes(b"stale")
        result = self._run({"/l1.pdf": (200, "application/pdf", self._pdf())},
                           allow_prefetch=False)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        meta = json.loads(orphan.meta_path.read_text(encoding="utf-8"))
        self.assertIs(meta["active"], False, "新作业启动必须回收旧 job 的僵尸 active 槽位")


# --------------------------------------------------------------------------- #
# 3. HTTP 接口：temp 状态 / 一键清理
# --------------------------------------------------------------------------- #
class TempRoutesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        init_portable_root(self.root)
        self.config = PortableConfig(temp_max_bytes=4096)
        self.manager = pipeline_manager.PipelineManager(self.root, config=self.config)
        app = web.Application()
        pipeline_manager.add_routes(app, self.manager, AccessGuard())
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    def _ws(self):
        return TempWorkspace(init_portable_root(self.root), self.config)

    async def test_status_reports_usage_quota_and_review_hold(self):
        ws = self._ws()
        active = ws.allocate(job_id=1, item_id=1, source="openalex")
        active.path.write_bytes(b"a" * 100)
        idle = ws.allocate(job_id=1, item_id=2, source="openalex")
        idle.path.write_bytes(b"b" * 200)
        ws.release(idle)
        held_src = ws.allocate(job_id=1, item_id=3, source="openalex")
        held_src.path.write_bytes(b"c" * 300)
        ws.release(held_src)
        held = ws.hold_for_review(held_src.path)

        response = await self.client.get("/api/pipeline/temp/status")
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["usage_bytes"], 300)
        self.assertEqual(body["quota_bytes"], 4096)
        self.assertEqual(body["file_count"], 2)
        self.assertEqual(body["active_count"], 1)
        self.assertEqual(body["review_hold_bytes"], 300)
        self.assertEqual(body["review_hold_count"], 1)
        self.assertEqual(body["root"], str(ws.root))
        self.assertTrue(Path(held).is_file())

    async def test_clean_frees_idle_and_reclaims_active_but_keeps_review_hold(self):
        ws = self._ws()
        active = ws.allocate(job_id=1, item_id=1, source="openalex")
        active.path.write_bytes(b"a" * 150)
        idle = ws.allocate(job_id=1, item_id=2, source="openalex")
        idle.path.write_bytes(b"b" * 250)
        ws.release(idle)
        held_src = ws.allocate(job_id=1, item_id=3, source="openalex")
        held_src.path.write_bytes(b"c" * 120)
        ws.release(held_src)
        held = ws.hold_for_review(held_src.path)
        plans_dir = ws.root / "ui_plans"
        plans_dir.mkdir(parents=True, exist_ok=True)
        plan_file = plans_dir / "keep.json"
        plan_file.write_text("{}", encoding="utf-8")

        response = await self.client.post("/api/pipeline/temp/clean")
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["freed_bytes"], 400)
        self.assertEqual(body["removed_count"], 2)
        self.assertEqual(body["usage_bytes"], 0)
        self.assertEqual(body["quota_bytes"], 4096)
        self.assertEqual(body["review_hold_bytes"], 120)
        self.assertEqual(body["review_hold_count"], 1)
        self.assertTrue(Path(held).is_file())
        self.assertTrue(plan_file.is_file())

    async def test_clean_refuses_with_busy_while_running(self):
        ws = self._ws()
        idle = ws.allocate(job_id=1, item_id=1, source="openalex")
        idle.path.write_bytes(b"a" * 90)
        ws.release(idle)
        with mock.patch.object(self.manager, "is_running", return_value=True):
            response = await self.client.post("/api/pipeline/temp/clean")
            body = await response.json()
        self.assertEqual(response.status, 409, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "E_PIPELINE_BUSY")
        self.assertEqual(body["detail"], "Stage-2 正在运行，请先暂停再清理临时缓存")
        self.assertTrue(idle.path.exists(), "运行中拒绝清理时不得删除任何文件")


# --------------------------------------------------------------------------- #
# 4. OpenAlex 滑窗预取 + should_stop / on_chunk
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, payload) -> None:
        self.status = 200
        self._body = json.dumps(payload).encode("utf-8")

    def read(self, _n=-1):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpenAlexTransport:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.calls: list = []

    def open_stream(self, url, headers=None):  # noqa: ARG002
        self.calls.append(url)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return _FakeResponse(item)


class BatchPrefetchUnitTests(unittest.TestCase):
    def test_on_chunk_reports_and_should_stop_breaks_remaining_batches(self):
        dois = ["10.1234/d%d" % index for index in range(120)]
        transport = _FakeOpenAlexTransport([{"results": []}, {"results": []}])
        chunks: list = []

        def on_chunk(done, total):
            chunks.append((done, total))

        def should_stop():
            return len(chunks) >= 1

        cache = batch_prefetch_openalex(
            dois, transport, api_key=KEY, base_url="http://openalex.test",
            should_stop=should_stop, on_chunk=on_chunk)
        self.assertEqual(cache, {})
        self.assertEqual(len(transport.calls), 1, "命中 should_stop 后不得再发下一批")
        self.assertEqual(chunks, [(50, 120)])

    def test_later_batch_failure_keeps_earlier_cache(self):
        dois = ["10.1234/p%d" % index for index in range(120)]
        first = {"results": [{"doi": "https://doi.org/" + dois[0],
                              "has_content": {"pdf": True},
                              "content_urls": {"pdf": "https://content.test/a.pdf"}}]}
        transport = _FakeOpenAlexTransport([first, OSError("boom")])
        cache = batch_prefetch_openalex(dois, transport, api_key=KEY,
                                        base_url="http://openalex.test")
        self.assertIn(dois[0], cache)
        self.assertEqual([c.url for c in cache[dois[0]]["fast_candidates"]],
                         ["https://content.test/a.pdf"])
        self.assertEqual(len(transport.calls), 2, "第二批失败后不再请求第三批")

    def test_first_batch_failure_still_returns_empty_cache(self):
        transport = _FakeOpenAlexTransport([OSError("offline")])
        cache = batch_prefetch_openalex(
            ["10.1234/x"], transport, api_key=KEY, base_url="http://openalex.test",
            should_stop=lambda: False, on_chunk=lambda *_a: (_ for _ in ()).throw(RuntimeError()))
        self.assertEqual(cache, {})

    def test_on_chunk_exception_is_swallowed(self):
        dois = ["10.1234/c%d" % index for index in range(100)]
        transport = _FakeOpenAlexTransport([{"results": []}, {"results": []}])

        def boom(_done, _total):
            raise RuntimeError("ui callback failed")

        cache = batch_prefetch_openalex(dois, transport, api_key=KEY,
                                        base_url="http://openalex.test", on_chunk=boom)
        self.assertEqual(cache, {})
        self.assertEqual(len(transport.calls), 2)


class _PrefetchOnlyChain:
    """只挂 openalex_content 的轻量链：主循环每条都拿不到候选（不联网）。"""

    def __init__(self, transport) -> None:
        self.allow_prefetch = True
        self.content = OpenAlexContentAdapter(transport, base_url="http://openalex.test",
                                              api_key=KEY)
        self.order = [self.content]

    def collect_candidates(self, doi, *, target="A", batch_id=None, item_id="0",
                           skip_sources=None):
        return [], [{"source": "openalex_content", "code": "NO_CANDIDATE"}]


class SlidingWindowPrefetchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib-a"
        self.lib.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.paths.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.lib))

    def _records(self, count=120):
        return [BibRecord(doi="10.1234/w%d" % index,
                          title="Window prefetch probe %d" % index,
                          first_author_family="Smith", year=2020,
                          confirmation_status="confirmed", tier="A")
                for index in range(count)]

    def test_first_window_only_prefetches_100_dois(self):
        transport = _FakeOpenAlexTransport([
            {"results": []}, {"results": []}, {"results": []}])
        chain = _PrefetchOnlyChain(transport)
        window_calls: list = []
        original = orchestrator._prefetch_openalex_batch

        def spy(chain_arg, dois, *, explicit, should_stop=None, on_chunk=None):
            window_calls.append(list(dois))
            return original(chain_arg, dois, explicit=explicit,
                            should_stop=should_stop, on_chunk=on_chunk)

        stop = {"value": False}

        def on_progress(event):
            if event.get("stage") == "RUNNING":
                stop["value"] = True

        with mock.patch.object(orchestrator, "_prefetch_openalex_batch", side_effect=spy):
            result = execute_bib_records(
                self.db, self.paths, PortableConfig(), "lib-a", self._records(120),
                source_chain=chain, allow_network=True, validator_backend=object(),
                should_stop=lambda: stop["value"], on_progress=on_progress)
        self.assertEqual(result.stage, "PAUSED")
        self.assertEqual(result.counts["remaining"], 119)
        self.assertEqual(len(window_calls), 1, "首轮只应预取一个 100 条窗口")
        self.assertEqual(len(window_calls[0]), 100)
        self.assertEqual(len(transport.calls), 2,
                         "100 条 = 2 批 HTTP 请求，不是把 120 条一次打完")

    def test_should_stop_during_initial_window_pauses_gracefully(self):
        transport = _FakeOpenAlexTransport([
            {"results": []}, {"results": []}, {"results": []}])
        chain = _PrefetchOnlyChain(transport)
        events: list = []
        calls = {"count": 0}

        def should_stop():
            calls["count"] += 1
            return calls["count"] >= 2

        result = execute_bib_records(
            self.db, self.paths, PortableConfig(), "lib-a", self._records(120),
            source_chain=chain, allow_network=True, validator_backend=object(),
            should_stop=should_stop,
            on_progress=lambda event: events.append(event))
        self.assertEqual(result.stage, "PAUSED")
        self.assertEqual(result.counts["remaining"], 120)
        self.assertEqual(result.counts["total"], 0)
        self.assertEqual(len(transport.calls), 1, "should_stop 触发后不得死等后续请求")
        prefetch_events = [e for e in events if e.get("stage") == "PREFETCH"]
        self.assertTrue(prefetch_events, "预取期间必须推送 PREFETCH 进度事件")
        self.assertIn("正在预取 OpenAlex 元数据（50/100）", prefetch_events[0]["detail"])


# --------------------------------------------------------------------------- #
# 5. L2 断路器记账 + 按源短路
# --------------------------------------------------------------------------- #
class _CountingL2Stub:
    def __init__(self, name: str, *, enabled: bool = True, candidate_url: str | None = None,
                 code: str = "NO_CANDIDATE") -> None:
        self.name = name
        self.enabled = enabled
        self.candidate_url = candidate_url
        self.code = code
        self.calls = 0
        self.kwargs_seen: list = []

    def fetch(self, **kwargs):
        self.calls += 1
        self.kwargs_seen.append(dict(kwargs))
        if self.candidate_url:
            return SourceResult(self.name, "CANDIDATES", [
                Candidate(self.name, self.candidate_url,
                          doi=str(kwargs.get("doi") or ""), note="l2_mirror",
                          referer=None)])
        return SourceResult(self.name, self.code, [], self.code)


class L2CircuitAndOnlySourcesTests(_TransportMixin, unittest.TestCase):
    def test_libgen_transport_errors_trip_cooldown_and_stop_requests(self):
        adapter = _CountingL2Stub("libgen", code="TRANSPORT_ERROR")
        chain = SourceChain([adapter],
                            PortableConfig(enable_shadow_library_fallback=True),
                            sleep=lambda _s: None, min_interval_seconds=0)
        for _ in range(5):
            rows, trail = chain.collect_last_resort_candidates("10.1/x", l1_exhausted=True)
            self.assertEqual(rows, [])
            self.assertEqual([row["code"] for row in trail], ["TRANSPORT_ERROR"])
        self.assertEqual(adapter.calls, 5)
        rows, trail = chain.collect_last_resort_candidates("10.1/x", l1_exhausted=True)
        self.assertEqual(rows, [])
        self.assertEqual(trail[0]["code"], "COOLDOWN_SKIPPED")
        self.assertGreater(trail[0]["cooldown_remaining"], 0)
        self.assertEqual(adapter.calls, 5, "冷却期不得再发请求")

    def test_only_sources_filters_adapters_case_insensitively(self):
        libgen = _CountingL2Stub("libgen")
        annas = _CountingL2Stub("annas_archive")
        chain = SourceChain([libgen, annas],
                            PortableConfig(enable_shadow_library_fallback=True),
                            sleep=lambda _s: None, min_interval_seconds=0)
        _rows, trail = chain.collect_last_resort_candidates(
            "10.1/x", l1_exhausted=True, only_sources={"LIBGEN"})
        self.assertEqual([row["source"] for row in trail], ["libgen"])
        self.assertEqual((libgen.calls, annas.calls), (1, 0))

        _rows, trail = chain.collect_last_resort_candidates(
            "10.1/x", l1_exhausted=False, only_sources={"libgen"})
        self.assertEqual(trail, [{"source": "libgen", "code": "SKIPPED_L1_NOT_EXHAUSTED"}])
        self.assertEqual((libgen.calls, annas.calls), (1, 0))


@REQUIRES_PDF
class L2ShortCircuitEndToEndTests(_TransportMixin, unittest.TestCase):
    def setUp(self) -> None:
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

    def _record(self, doi=DOI_ALPHA):
        return BibRecord(doi=doi, title=TITLE_ALPHA, first_author_family="Smith",
                         year=2020, confirmation_status="confirmed", tier="A")

    def _pdf(self, doi=DOI_ALPHA):
        return make_pdf(self.base / ("l2-%s.pdf" % doi.replace("/", "-")),
                        ["doi:%s" % doi, "Smith Wei", "2020", TITLE_ALPHA]).read_bytes()

    def _chain(self, server, l1, *, scihub_enabled=True, libgen=None, annas=None,
               config=None):
        adapters = [
            LastResortShadowAdapter(enabled=scihub_enabled,
                                    transport=self._transport(), mirrors=[server.base],
                                    sleep=lambda _s: None),
            libgen or _CountingL2Stub("libgen"),
            annas or _CountingL2Stub("annas_archive"),
            l1,
        ]
        return SourceChain(
            adapters,
            config or PortableConfig(enable_shadow_library_fallback=scihub_enabled),
            sleep=lambda _s: None, min_interval_seconds=0, max_attempts=1)

    def _run(self, chain, *, allow_prefetch=False):
        if allow_prefetch:
            chain.allow_prefetch = True
        return execute_bib_records(
            self.db, self.paths,
            PortableConfig(enable_shadow_library_fallback=True), "lib-a",
            [self._record()], source_chain=chain, allow_network=True)

    def _scihub_hits(self, server) -> list:
        return [row for row in server.requests
                if row["path"].startswith("/10.1234/")
                or row["path"].startswith("/downloads/")]

    def test_scihub_hit_short_circuits_libgen_and_annas_sync(self):
        landing = ("<html><body><iframe src='/downloads/paper.pdf'></iframe>"
                   "</body></html>").encode("utf-8")
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", landing),
                "/downloads/paper.pdf": (200, "application/pdf", self._pdf()),
            })
            libgen = _CountingL2Stub("libgen")
            annas = _CountingL2Stub("annas_archive")
            chain = self._chain(server, _FailingSource("openaire", "NO_CANDIDATE"),
                                libgen=libgen, annas=annas)
            result = self._run(chain, allow_prefetch=False)
            hits = self._scihub_hits(server)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertTrue(hits, "scihub 必须真的被请求过")
        self.assertEqual(libgen.calls, 0, "scihub 命中后 libgen 零请求")
        self.assertEqual(annas.calls, 0, "scihub 命中后 annas_archive 零请求")

    def test_scihub_hit_short_circuits_libgen_and_annas_isolated(self):
        landing = ("<html><body><iframe src='/downloads/paper.pdf'></iframe>"
                   "</body></html>").encode("utf-8")
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (200, "text/html", landing),
                "/downloads/paper.pdf": (200, "application/pdf", self._pdf()),
            })
            libgen = _CountingL2Stub("libgen")
            annas = _CountingL2Stub("annas_archive")
            chain = self._chain(server, _FailingSource("openaire", "NO_CANDIDATE"),
                                libgen=libgen, annas=annas)
            result = self._run(chain, allow_prefetch=True)
            hits = self._scihub_hits(server)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertTrue(hits, "scihub 必须真的被请求过")
        self.assertEqual(libgen.calls, 0, "scihub 命中后 libgen 零请求")
        self.assertEqual(annas.calls, 0, "scihub 命中后 annas_archive 零请求")

    def test_scihub_miss_falls_back_to_libgen_and_stops_before_annas(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (404, "text/plain", b"not found"),
                "/libgen.pdf": (200, "application/pdf", self._pdf()),
            })
            libgen = _CountingL2Stub("libgen", candidate_url=server.base + "/libgen.pdf")
            annas = _CountingL2Stub("annas_archive")
            chain = self._chain(server, _FailingSource("openaire", "NO_CANDIDATE"),
                                libgen=libgen, annas=annas)
            result = self._run(chain)
            scihub_hits = self._scihub_hits(server)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertTrue(scihub_hits, "scihub 失败前必须真的尝试过")
        self.assertGreaterEqual(libgen.calls, 1, "scihub 无候选时必须顺延到 libgen")
        self.assertEqual(annas.calls, 0, "libgen 命中即短路，annas_archive 零请求")

    def test_libgen_miss_falls_back_to_annas_archive(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/10.1234/alpha": (404, "text/plain", b"not found"),
                "/annas.pdf": (200, "application/pdf", self._pdf()),
            })
            libgen = _CountingL2Stub("libgen")
            annas = _CountingL2Stub("annas_archive",
                                    candidate_url=server.base + "/annas.pdf")
            chain = self._chain(server, _FailingSource("openaire", "NO_CANDIDATE"),
                                libgen=libgen, annas=annas)
            result = self._run(chain)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertGreaterEqual(libgen.calls, 1)
        self.assertGreaterEqual(annas.calls, 1, "前两个 L2 源都失败后必须顺延到 annas")

    def test_switch_off_makes_zero_l2_requests(self):
        with LocalServer({}) as server:
            libgen = _CountingL2Stub("libgen", enabled=False)
            annas = _CountingL2Stub("annas_archive", enabled=False)
            chain = self._chain(server, _FailingSource("openaire", "NO_CANDIDATE"),
                                scihub_enabled=False, libgen=libgen, annas=annas,
                                config=PortableConfig(enable_shadow_library_fallback=False))
            result = execute_bib_records(
                self.db, self.paths, PortableConfig(), "lib-a", [self._record()],
                source_chain=chain, allow_network=True)
            hits = self._scihub_hits(server)
        self.assertEqual(result.counts["archived_new"], 0)
        self.assertEqual(libgen.calls, 0)
        self.assertEqual(annas.calls, 0)
        self.assertEqual(hits, [], "开关关闭时 L2 必须 100% 零请求")

    def test_l1_success_never_requests_l2(self):
        with LocalServer({}) as server:
            server.server.cfg["routes"].update({
                "/l1.pdf": (200, "application/pdf", self._pdf()),
            })
            libgen = _CountingL2Stub("libgen")
            annas = _CountingL2Stub("annas_archive")
            chain = self._chain(server, _FixedSource("europepmc", server.base + "/l1.pdf"),
                                libgen=libgen, annas=annas)
            result = self._run(chain)
            hits = self._scihub_hits(server)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(libgen.calls, 0)
        self.assertEqual(annas.calls, 0)
        self.assertEqual(hits, [], "L1 命中时不得进入阶段 C（零 L2 请求）")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
