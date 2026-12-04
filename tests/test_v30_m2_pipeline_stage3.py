"""V3.0-M2：发现/直播式 Stage-2/Stage-3 桥的离线验收。

守四件事：

1. **发现零锁**：``/api/discover`` 只解析输入，不开库、不写库；
2. **Stage-2 锁卫生**：跑批期间锁被持有，跑完/暂停后 ``.litman.lock`` 立刻消失，
   期间只读请求快速失败而不是排队死等；
3. **Stage-3 只认确定性证据**：导出清单 → 暂存目录 → 批量归档走同一条
   ``archive_verified`` 路径，单页预览默认拒收；
4. **终端写入要鉴权**：``POST /api/terminal/sessions/{sid}/input`` 无 token 401。

全部离线：discovery 用 ``offline=True`` 或纯 DOI 列表（不发一个请求），
Stage-2 用注入的假执行器，Chrome 用注入的假探测器/假启动器。
"""

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from aiohttp import ClientSession, FormData, WSMsgType  # noqa: E402

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from litman.archive import PROCESSED_DIRNAME  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery.bib_record import BibRecord  # noqa: E402
from litman.pipeline.orchestrator import PipelineResult  # noqa: E402
from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402
from litman.reporting import (  # noqa: E402
    MANIFEST_SCHEMA,
    suggested_staging_filename,
)
from litman.server import db_access  # noqa: E402
from litman.server.pipeline_manager import PipelineManager  # noqa: E402
from litman.server.pty_manager import TerminalError  # noqa: E402
from litman.server.stage3_bridge import Stage3Bridge  # noqa: E402

REQUIRES_PDF = unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")


def make_pdf(path: Path, lines, pages: int = 2) -> Path:
    """合成的多页 PDF：第 1 页写字，其余页只有正文（避开单页预览拦截）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    document = pymupdf.open()
    for index in range(pages):
        page = document.new_page()
        y = 72
        for line in (lines if index == 0 else ["Body text continued."]):
            page.insert_text((72, y), line, fontsize=12)
            y += 18
    document.save(str(path))
    document.close()
    return path


def confirmed(doi: str, title: str = "") -> dict:
    return {"doi": doi, "title": title or doi, "confirmation_status": "confirmed",
            "decided_by": "direct_doi", "source": "direct_doi", "tier": "DIRECT"}


class FakeExecutor:
    """Mimics ``execute_bib_records`` without a single network call."""

    def __init__(self, *, delay: float = 0.01) -> None:
        self.delay = delay
        self.jobs: list = []

    def __call__(self, db, paths, config, library_id, records, **kwargs):
        on_progress = kwargs.get("on_progress")
        should_stop = kwargs.get("should_stop")
        job_id = db.create_job(library_id, "pipeline")
        self.jobs.append(job_id)
        counts = {"total": 0, "archived_new": 0, "failed": 0, "remaining": 0}
        items = []
        paused = False
        for index, record in enumerate(records):
            if should_stop is not None and should_stop():
                paused = True
                counts["remaining"] = len(records) - index
                break
            time.sleep(self.delay)
            counts["total"] += 1
            counts["archived_new"] += 1
            items.append({"doi": record.doi, "title": record.title,
                          "status": "archived_new", "stage": "SUCCESS", "rel_path": "x.pdf"})
            if on_progress is not None:
                on_progress({"phase": "stage2", "index": index + 1,
                             "total": len(records), "doi": record.doi or "",
                             "stage": "RUNNING", "counts": dict(counts), "detail": ""})
        stage = "PAUSED" if paused else "COMPLETED"
        db.update_job_state(job_id, "PAUSED" if paused else "DONE", stage=stage)
        return PipelineResult(ok=True, mode="two-stage", stage=stage, library_id=library_id,
                              job_id=job_id, counts=counts, items=items)


class FakeTerminals:
    """Records writes; unknown ids raise the same code the real manager does."""

    def __init__(self) -> None:
        self.writes: list = []

    def write(self, sid: str, data: str) -> None:
        if sid != "live-tab":
            raise TerminalError("E_PTY_UNKNOWN", sid)
        self.writes.append((sid, data))


class _ServerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        self.campus = base / "campus-lit"
        self.campus.mkdir()
        save_config(self.paths, PortableConfig(campus_lit_dir=str(self.campus),
                                               campus_chrome_port=9333))
        self.library_dir = base / "lib-a"
        self.library_dir.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.executor = FakeExecutor()
        self.terminals = FakeTerminals()
        self.chrome_calls: list = []
        self.chrome_up = False
        self.manager = PipelineManager(self.root, execute_fn=self.executor)
        bridge = Stage3Bridge(
            self.root, terminal_manager=self.terminals,
            chrome_probe=lambda port, timeout=0.25: self.chrome_up,
            chrome_launcher=self._launch_chrome,
            ready_timeout=0.3)
        from litman.server.app import start_server

        self.handle = await start_server(self.root, self.web, pipeline_manager=self.manager,
                                         stage3_bridge=bridge)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()

    def _launch_chrome(self, plan):
        """Stand-in for a real launch: the fake port opens right after it runs."""
        self.chrome_calls.append(plan)
        self.chrome_up = True

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self.manager.shutdown(timeout=5.0)
        self._tmp.cleanup()

    def headers(self, **extra) -> dict:
        merged = {"X-Litman-Token": self.token}
        merged.update(extra)
        return merged

    def lock(self) -> Path:
        return self.root / "data" / ".litman.lock"

    def register_library(self, library_id: str = "lib-a") -> None:
        database = Database(self.root)
        try:
            database.register_library(library_id, "A", str(self.library_dir))
        finally:
            database.close()


class DiscoverTests(_ServerCase):
    async def test_doi_list_text_parses_offline_and_takes_no_lock(self):
        payload = {"text": "10.1234/alpha\nhttps://doi.org/10.1234/beta\n", "offline": True}
        async with self.session.post(self.base + "/api/discover", json=payload,
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 200)
            body = await response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["input_kind"], "doi_list")
        self.assertEqual(body["counts"], {"total": 2, "confirmed": 2, "review": 0,
                                          "not_found": 0})
        self.assertEqual([record["doi"] for record in body["records"]],
                         ["10.1234/alpha", "10.1234/beta"])
        self.assertFalse(self.lock().exists(), "discovery must never take the DB lock")
        self.assertEqual(list(self.paths.temp.glob("ui_discover/*")), [],
                         "the staging upload must be deleted in finally")

    async def test_free_text_offline_returns_records_without_network(self):
        payload = {"text": "Zhang W. Deep learning for atoms. Nature. 2020;12:1-9.",
                   "offline": True, "use_grobid": False}
        async with self.session.post(self.base + "/api/discover", json=payload,
                                     headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertGreaterEqual(body["counts"]["total"], 1)
        self.assertEqual(body["llm_summary"]["applied"], False)
        self.assertFalse(self.lock().exists())

    async def test_multipart_upload_is_staged_and_removed(self):
        form = FormData()
        form.add_field("file", b"10.1234/gamma\n", filename="refs.txt",
                       content_type="text/plain")
        form.add_field("offline", "1")
        async with self.session.post(self.base + "/api/discover", data=form,
                                     headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(body["source_name"], "refs.txt")
        self.assertEqual(body["records"][0]["doi"], "10.1234/gamma")
        self.assertEqual(list(self.paths.temp.glob("ui_discover/*")), [])

    async def test_upload_with_wrong_suffix_is_rejected(self):
        form = FormData()
        form.add_field("file", b"MZ", filename="tool.exe")
        async with self.session.post(self.base + "/api/discover", data=form,
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 400)
            body = await response.json()
        self.assertEqual(body["error"], "E_DISCOVER_TYPE")
        self.assertEqual(list(self.paths.temp.glob("ui_discover/*")), [])

    async def test_empty_and_missing_path_are_rejected(self):
        async with self.session.post(self.base + "/api/discover", json={},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "E_DISCOVER_NO_INPUT")
        async with self.session.post(self.base + "/api/discover",
                                     json={"file_path": str(self.root / "nope.txt")},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "E_DISCOVER_PATH")

    async def test_local_file_path_is_read_but_never_deleted(self):
        source = Path(self._tmp.name) / "my-refs.txt"
        source.write_text("10.1234/delta\n", encoding="utf-8")
        async with self.session.post(self.base + "/api/discover",
                                     json={"file_path": str(source), "offline": True},
                                     headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(body["source_name"], "my-refs.txt")
        self.assertTrue(source.is_file(), "a user-supplied path is read-only")

    async def test_discover_requires_token(self):
        async with self.session.post(self.base + "/api/discover", json={"text": "x"}
                                     ) as response:
            self.assertEqual(response.status, 401)


class LibraryTests(_ServerCase):
    async def test_empty_then_registered(self):
        async with self.session.get(self.base + "/api/libraries",
                                    headers=self.headers()) as response:
            body = await response.json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["libraries"], [])

        self.register_library()
        async with self.session.get(self.base + "/api/libraries",
                                    headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual([entry["id"] for entry in body["libraries"]], ["lib-a"])
        self.assertFalse(self.lock().exists())


class PipelineTests(_ServerCase):
    def _start(self, *, records=None, library_id="lib-a", allow_network=False):
        return self.session.post(
            self.base + "/api/pipeline/start",
            json={"library_id": library_id,
                  "records": (records if records is not None
                             else [confirmed("10.1234/a"), confirmed("10.1234/b")]),
                  "allow_network": allow_network},
            headers=self.headers())

    async def test_live_progress_over_websocket_and_lock_released_at_the_end(self):
        self.register_library()
        ws_url = ("ws://127.0.0.1:%d/ws/pipeline?token=%s"
                  % (self.handle.port, self.token))
        websocket = await self.session.ws_connect(
            ws_url, headers={"Origin": self.handle.guard.origin})
        try:
            first = json.loads((await asyncio.wait_for(websocket.receive(), 10)).data)
            self.assertEqual(first["type"], "snapshot")
            self.assertEqual(first["snapshot"]["state"], "IDLE")

            async with self._start() as response:
                self.assertEqual(response.status, 202)
                self.assertEqual((await response.json())["total"], 2)

            progress, final = [], None
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                message = await asyncio.wait_for(websocket.receive(), 20)
                if message.type == WSMsgType.TEXT:
                    event = json.loads(message.data)
                    if event["type"] == "progress":
                        progress.append(event)
                    elif event["type"] in ("done", "error"):
                        final = event
                elif message.type in (WSMsgType.CLOSE, WSMsgType.CLOSED,
                                      WSMsgType.ERROR):
                    break
                if final is not None and message.type == WSMsgType.CLOSE:
                    break
        finally:
            await websocket.close()

        self.assertTrue(progress, "no progress event reached the socket")
        self.assertEqual(progress[-1]["progress"]["index"], 2)
        self.assertIsNotNone(final, "the run never reported done")
        self.assertEqual(final["type"], "done")
        self.assertEqual(final["snapshot"]["state"], "DONE")
        self.assertEqual(final["snapshot"]["counts"]["archived_new"], 2)
        self.assertFalse(self.lock().exists(), "lock must be gone once the run ends")

        async with self.session.get(self.base + "/api/pipeline/status",
                                    headers=self.headers()) as response:
            status = await response.json()
        self.assertEqual(status["state"], "DONE")
        self.assertIsNotNone(status["job_id"])
        self.assertEqual(status["unresolved_count"], 0)

        # The lock is genuinely available again: a fresh reader can open the DB.
        with db_access.short_db(self.root) as database:
            self.assertEqual(len(database.list_libraries()), 1)
        self.assertFalse(self.lock().exists())

    async def test_second_start_is_rejected_while_running(self):
        self.register_library()
        self.executor.delay = 0.2
        records = [confirmed("10.1234/slow-%d" % index) for index in range(6)]
        async with self._start(records=records) as response:
            self.assertEqual(response.status, 202)
            await response.json()
        async with self._start(records=records) as response:
            self.assertEqual(response.status, 409)
            self.assertEqual((await response.json())["error"], "E_PIPELINE_BUSY")

        self.assertTrue(self.manager.request_stop())
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and self.manager.state in ("RUNNING", "STOPPING"):
            await asyncio.sleep(0.05)
        self.assertEqual(self.manager.state, "PAUSED")
        self.assertFalse(self.lock().exists())

    async def test_stop_is_cooperative_and_leaves_remaining(self):
        self.register_library()
        self.executor.delay = 0.15
        records = [confirmed("10.1234/stop-%d" % index) for index in range(8)]
        async with self._start(records=records) as response:
            self.assertEqual(response.status, 202)
        await asyncio.sleep(0.25)
        async with self.session.post(self.base + "/api/pipeline/stop",
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 200)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and self.manager.state in ("RUNNING", "STOPPING"):
            await asyncio.sleep(0.05)
        snapshot = self.manager.snapshot()
        self.assertEqual(snapshot["state"], "PAUSED")
        self.assertLess(snapshot["counts"]["total"], len(records))
        self.assertGreater(snapshot["counts"]["remaining"], 0)
        self.assertFalse(self.lock().exists(), "a pause must not keep the lock")

    async def test_stop_when_idle_is_a_conflict(self):
        async with self.session.post(self.base + "/api/pipeline/stop",
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 409)

    async def test_unconfirmed_record_and_missing_library_are_rejected(self):
        self.register_library()
        async with self._start(records=[{"doi": "10.1234/x",
                                               "confirmation_status": "review"}]
                                     ) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "E_RECORD_UNCONFIRMED")

        async with self._start(library_id="ghost") as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "E_LIBRARY_MISSING")

        async with self._start(records=[]) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "E_BAD_RECORDS")
        self.assertFalse(self.lock().exists())

    async def test_readers_fail_fast_while_stage2_holds_the_lock(self):
        self.register_library()
        self.executor.delay = 0.3
        records = [confirmed("10.1234/busy-%d" % index) for index in range(4)]
        async with self._start(records=records) as response:
            self.assertEqual(response.status, 202)
        await asyncio.sleep(0.15)

        started = time.monotonic()
        async with self.session.get(self.base + "/api/overview",
                                    headers=self.headers()) as response:
            payload = await response.json()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0, "a busy DB must degrade, not block")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "E_DB_LOCKED")

        async with self.session.get(self.base + "/api/libraries",
                                    headers=self.headers()) as response:
            self.assertEqual(response.status, 409)
            self.assertTrue((await response.json())["busy"])

        self.manager.request_stop()
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and self.manager.state in ("RUNNING", "STOPPING"):
            await asyncio.sleep(0.05)
        self.assertFalse(self.lock().exists())

    async def test_status_before_any_run_is_idle(self):
        async with self.session.get(self.base + "/api/pipeline/status",
                                    headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(body["state"], "IDLE")
        self.assertIsNone(body["job_id"])
        self.assertEqual(body["items"], [])


class Stage3Tests(_ServerCase):
    def make_job(self, doi: str = "10.1234/alpha", *, title="Alpha Wonder",
                 author="Zhang", year=2020, state=None) -> tuple:
        database = Database(self.root)
        try:
            if database.get_library("lib-a") is None:
                database.register_library("lib-a", "A", str(self.library_dir))
            job_id = database.create_job("lib-a", "pipeline")
            item_id = database.add_job_item(job_id, doi, "discovery")
            database.upsert_work(doi=doi, title=title, first_author_family=author,
                                 year=year, kind="ARTICLE",
                                 bib={"journal": "Journal of Tests",
                                      "authors": [author or ""]})
            if state:
                database.update_item_stage(item_id, state, state=state, verified=True)
            return job_id, item_id
        finally:
            database.close()

    async def test_unresolved_reports_state_without_holding_the_lock(self):
        self.make_job()
        async with self.session.get(self.base + "/api/stage3/unresolved?job_id=latest",
                                    headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["unresolved_count"], 1)
        item = body["items"][0]
        self.assertEqual(item["doi"], "10.1234/alpha")
        self.assertEqual(item["suggested_filename"],
                         suggested_staging_filename("10.1234/alpha"))
        self.assertEqual(body["chrome_port"], 9333)
        self.assertFalse(body["chrome_running"])
        self.assertEqual(Path(body["staging_dir"]), self.campus / "staging_browser")
        self.assertEqual(Path(body["manifest_path"]), self.campus / "unresolved.json")
        self.assertEqual(body["staging_pdf_count"], 0)
        self.assertFalse(self.lock().exists())

    async def test_unresolved_without_any_job_is_empty_not_an_error(self):
        async with self.session.get(self.base + "/api/stage3/unresolved",
                                    headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200)
        self.assertIsNone(body["job_id"])
        self.assertEqual(body["unresolved_count"], 0)

    async def test_export_writes_the_manifest_and_suggests_a_prompt(self):
        self.make_job()
        async with self.session.post(self.base + "/api/stage3/export",
                                     json={"job_id": "latest"},
                                     headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        manifest = Path(body["path"])
        self.assertEqual(manifest, self.campus / "unresolved.json")
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], MANIFEST_SCHEMA)
        self.assertEqual(payload["unresolved_count"], 1)
        self.assertIn("127.0.0.1:9333", body["prompt"])
        self.assertIn("staging_browser", body["prompt"])
        self.assertFalse(self.lock().exists())

    async def test_export_without_a_job_reports_missing(self):
        async with self.session.post(self.base + "/api/stage3/export", json={},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "E_JOB_MISSING")

    async def test_launch_chrome_prefers_an_already_running_instance(self):
        self.chrome_up = True
        async with self.session.post(self.base + "/api/stage3/launch-chrome", json={},
                                     headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["already_running"])
        self.assertEqual(body["port"], 9333)
        self.assertEqual(self.chrome_calls, [], "must not spawn a second Chrome")

    async def test_launch_chrome_requires_the_script_then_calls_the_launcher(self):
        from litman.server import stage3_bridge

        with mock.patch.object(stage3_bridge, "resolve_browser", return_value=None):
            async with self.session.post(self.base + "/api/stage3/launch-chrome", json={},
                                         headers=self.headers()) as response:
                self.assertEqual(response.status, 400)
                self.assertEqual((await response.json())["error"], "E_CHROME_NO_BROWSER")

        script = self.campus / "start-campus-chrome.ps1"
        script.write_text("# local launcher\n", encoding="utf-8")
        async with self.session.post(self.base + "/api/stage3/launch-chrome", json={},
                                     headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertFalse(body["already_running"])
        # V3.0 polish: the launcher receives the resolved plan, not a bare path,
        # so it can pass -Port and pick the fallback browser itself.
        plan = self.chrome_calls[0]
        self.assertEqual(plan.mode, "script")
        self.assertEqual(plan.script, script)
        self.assertEqual(plan.port, 9333)
        self.assertTrue(body["ready"])

    @REQUIRES_PDF
    async def test_import_archives_a_staged_pdf_and_moves_it(self):
        self.make_job()
        staging = self.campus / "staging_browser"
        staging.mkdir()
        source = make_pdf(staging / suggested_staging_filename("10.1234/alpha"),
                          ["doi:10.1234/alpha", "Zhang Wei", "2020", "Body"])
        async with self.session.post(self.base + "/api/stage3/export", json={},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 200)

        async with self.session.post(
                self.base + "/api/stage3/import",
                json={"library_id": "lib-a", "move_processed": True},
                headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(body["imported"], 1)
        self.assertEqual(body["counts"], {"SUCCESS": 1})
        self.assertEqual(body["items"][0]["status"], "SUCCESS")
        self.assertFalse(source.exists(), "a processed file must leave the staging dir")
        self.assertTrue(list((staging / PROCESSED_DIRNAME).iterdir()))
        self.assertFalse(self.lock().exists())

    @REQUIRES_PDF
    async def test_single_page_preview_is_refused_by_default(self):
        self.make_job("10.1234/preview", title="Preview Only")
        staging = self.campus / "staging_browser"
        staging.mkdir()
        source = make_pdf(staging / suggested_staging_filename("10.1234/preview"),
                          ["doi:10.1234/preview", "Zhang Wei", "2020"], pages=1)
        async with self.session.post(self.base + "/api/stage3/export", json={},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 200)

        async with self.session.post(self.base + "/api/stage3/import",
                                     json={"library_id": "lib-a", "move_processed": True},
                                     headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        entry = body["items"][0]
        self.assertNotEqual(entry["status"], "SUCCESS")
        self.assertEqual(entry["error_code"], "E_SINGLE_PAGE_PREVIEW")
        self.assertTrue(source.is_file(), "a refused preview stays in staging")

    async def test_import_requires_a_library(self):
        async with self.session.post(self.base + "/api/stage3/import", json={},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "E_LIBRARY_REQUIRED")


class TerminalInputTests(_ServerCase):
    async def test_writes_to_a_live_session(self):
        async with self.session.post(self.base + "/api/terminal/sessions/live-tab/input",
                                     json={"data": "help\r"}, headers=self.headers()
                                     ) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(self.terminals.writes, [("live-tab", "help\r")])

    async def test_unknown_session_is_404_and_empty_input_is_400(self):
        async with self.session.post(self.base + "/api/terminal/sessions/ghost/input",
                                     json={"data": "x"}, headers=self.headers()
                                     ) as response:
            self.assertEqual(response.status, 404)
            self.assertEqual((await response.json())["error"], "E_PTY_UNKNOWN")
        async with self.session.post(self.base + "/api/terminal/sessions/live-tab/input",
                                     json={"data": ""}, headers=self.headers()
                                     ) as response:
            self.assertEqual(response.status, 400)

    async def test_input_requires_the_token(self):
        async with self.session.post(self.base + "/api/terminal/sessions/live-tab/input",
                                     json={"data": "x"}) as response:
            self.assertEqual(response.status, 401)


class PipelineManagerUnitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "root"
        init_portable_root(self.root)
        self.library_dir = Path(self._tmp.name) / "lib"
        self.library_dir.mkdir()
        database = Database(self.root)
        try:
            database.register_library("lib-a", "A", str(self.library_dir))
        finally:
            database.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_double_start_raises_busy_without_touching_the_loop(self):
        executor = FakeExecutor(delay=0.2)
        manager = PipelineManager(self.root, execute_fn=executor)
        record = BibRecord(doi="10.1234/a", confirmation_status="confirmed",
                           decided_by="direct_doi", tier="DIRECT")

        async def _scenario() -> None:
            manager.start("lib-a", [record], loop=asyncio.get_running_loop())
            with self.assertRaises(Exception) as caught:
                manager.start("lib-a", [record], loop=asyncio.get_running_loop())
            self.assertEqual(getattr(caught.exception, "code", ""), "E_PIPELINE_BUSY")
            manager.shutdown(timeout=5.0)

        asyncio.run(_scenario())
        self.assertFalse(db_access.stage2_busy())

    def test_shutdown_clears_the_busy_flag(self):
        manager = PipelineManager(self.root, execute_fn=FakeExecutor())
        manager.shutdown()
        self.assertFalse(db_access.stage2_busy())


if __name__ == "__main__":
    unittest.main()
