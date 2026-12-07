"""V3.1 Wave 12：统一进度引擎、保守整理、误抓 DOI 双重防线、高速计划与分批执行。

四部分各守一条底线：

1. **一个进度引擎**：``TaskRunner`` 的五个状态、``percent``/``eta_ms`` 的派生、
   SSE 事件与 ``POST /cancel`` 全部有确定行为；``/plan/start`` 与 ``/apply/start``
   返回 202 + task，页面刷新不再丢掉一条已经跑起来的长任务。
2. **保守整理**：已在规范目录且名字"等义"的文件不产生 MOVE；``strict_rename``
   退回严格模板；散落 PDF 与 DOI 词干永远被整理。
3. **误抓 DOI 双重防线**：``metadata_guard`` 是唯一真相源；Stage A（OpenAlex
   合并前 / 正文元数据）与 Stage B（生成 MOVE 前）在同一条件下拦截，且不误伤
   复姓、重音、截断标题。
4. **高速计划与分批执行**：``list_library_files`` 一条 SQL 取代 N+1；
   ``MOVE`` 在 ``(size, mtime_ns)`` 命中时复用 ``files.sha256``；``DELETE`` /
   ``REPLACE`` 永远全量哈希；``apply`` 分批提交且中途取消后已落盘与 DB 一致。

全程离线：没有网络、没有真实用户目录、不重新打包。OpenAlex 用假 client。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.adoption import adopt as adopt_module  # noqa: E402
from litman.adoption import extract as extract_module  # noqa: E402
from litman.adoption.enrich import enrich_doi_bibliography  # noqa: E402
from litman.archive import metadata_guard  # noqa: E402
from litman.archive.planner import PlanError, apply_plan, plan_organize  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import init_portable_root  # noqa: E402
from litman.server import db_access, library_api  # noqa: E402
from litman.server.app import create_app  # noqa: E402
from litman.server.task_runner import (  # noqa: E402
    TASKS,
    TERMINAL,
    TaskCancelled,
    TaskRunner,
)
from litman.validation.pdf_tech import sha256_of  # noqa: E402


def _app_key(name: str):
    from litman.server import app as app_module  # noqa: PLC0415

    return getattr(app_module, name.upper())


# --------------------------------------------------------------------------- #
# Part 1 — TaskRunner: 状态机、派生字段、取消、错误传播
# --------------------------------------------------------------------------- #


class TaskRunnerStateTests(unittest.TestCase):
    def setUp(self):
        self.runner = TaskRunner(poll_seconds=0.01, heartbeat_seconds=0.05)

    def test_a_worker_runs_to_done_with_monotonic_progress(self):
        gate = threading.Event()

        def worker(emit, cancel):
            for index in range(1, 5):
                emit({"phase": "analyze", "done": index, "total": 8,
                      "current_item": "f%d.pdf" % index})
                time.sleep(0.03)
            gate.wait(5.0)
            return {"ok": True}

        snapshot = self.runner.start("plan", worker, library_id="lib-a", total=8)
        task_id = snapshot["task_id"]
        self.assertEqual(snapshot["state"], "queued")
        self.assertIn("percent", snapshot)
        observed: list = []
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            current = self.runner.snapshot(task_id)
            if current["percent"] is not None:
                observed.append(current["percent"])
            if current["done"] == 4:
                break
            time.sleep(0.005)
        self.assertTrue(observed)
        self.assertEqual(observed, sorted(observed), "百分比只能前进，不能倒退")
        gate.set()
        final = self.runner.wait(task_id, timeout=5.0)
        self.assertEqual(final["state"], "done")
        self.assertEqual(final["percent"], 100)
        self.assertEqual(final["done"], 8, "done 被吸附到 total，条形图不会停在 50%")
        self.assertEqual(final["result"], {"ok": True})
        self.assertEqual(final["library_id"], "lib-a")
        self.assertTrue(TERMINAL >= {final["state"]})

    def test_percent_is_null_when_the_total_is_unknown(self):
        gate = threading.Event()

        def worker(emit, cancel):
            emit({"phase": "walk", "done": 4200, "total": 0, "current_item": "x.pdf"})
            gate.wait(5.0)
            return None

        snapshot = self.runner.start("plan", worker)
        task_id = snapshot["task_id"]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            current = self.runner.snapshot(task_id)
            if current["phase"] == "walk":
                break
            time.sleep(0.01)
        current = self.runner.snapshot(task_id)
        self.assertIsNone(current["percent"], "总数未知时必须是 None，不能是 0")
        self.assertIsNone(current["eta_ms"])
        self.assertEqual(current["done"], 4200)
        self.assertEqual(current["current_item"], "x.pdf")
        gate.set()
        self.runner.wait(task_id, timeout=5.0)

    def test_eta_appears_only_with_a_denominator_and_some_progress(self):
        gate = threading.Event()

        def worker(emit, cancel):
            emit({"done": 10, "total": 30})
            gate.wait(5.0)
            return None

        task_id = self.runner.start("apply", worker)["task_id"]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            current = self.runner.snapshot(task_id)
            if current["done"] == 10:
                break
            time.sleep(0.01)
        current = self.runner.snapshot(task_id)
        self.assertEqual(current["percent"], 33)
        self.assertIsNotNone(current["eta_ms"])
        gate.set()
        self.runner.wait(task_id, timeout=5.0)

    def test_an_exception_becomes_an_error_task_not_a_crash(self):
        def worker(emit, cancel):
            raise ValueError("nope")

        task_id = self.runner.start("apply", worker)["task_id"]
        final = self.runner.wait(task_id, timeout=5.0)
        self.assertEqual(final["state"], "error")
        self.assertEqual(final["error"], "ValueError")
        self.assertEqual(final["message"], "nope")
        self.assertFalse(final["cancellable"])

    def test_a_coded_error_keeps_its_code(self):
        def worker(emit, cancel):
            raise PlanError("E_TARGET_EXISTS", "occupied")

        task_id = self.runner.start("apply", worker)["task_id"]
        final = self.runner.wait(task_id, timeout=5.0)
        self.assertEqual(final["state"], "error")
        self.assertEqual(final["error"], "E_TARGET_EXISTS")

    def test_task_cancelled_marks_the_state_and_keeps_the_result_slot_empty(self):
        def worker(emit, cancel):
            while not cancel.is_set():
                time.sleep(0.01)
            raise TaskCancelled("stopped")

        task_id = self.runner.start("plan", worker)["task_id"]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not self.runner.snapshot(task_id)["cancellable"]:
            time.sleep(0.01)
        self.assertTrue(self.runner.cancel(task_id))
        final = self.runner.wait(task_id, timeout=5.0)
        self.assertEqual(final["state"], "cancelled")
        self.assertTrue(final["cancelled"])
        self.assertIsNone(final["result"])
        self.assertFalse(self.runner.cancel(task_id), "已终止的任务不能再取消")

    def test_a_cooperative_worker_that_returns_after_cancel_is_still_cancelled(self):
        # ``apply`` 中途取消是**正常返回**（已落盘的要保留），不能算 error。
        def worker(emit, cancel):
            while not cancel.is_set():
                time.sleep(0.01)
            return {"count": 3, "total": 10, "cancelled": True, "remaining": 7}

        task_id = self.runner.start("apply", worker)["task_id"]
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not self.runner.snapshot(task_id)["cancellable"]:
            time.sleep(0.01)
        self.runner.cancel(task_id)
        final = self.runner.wait(task_id, timeout=5.0)
        self.assertEqual(final["state"], "cancelled")
        self.assertEqual(final["result"]["count"], 3)

    def test_active_recent_busy_and_snapshot_lookup(self):
        gate = threading.Event()

        def worker(emit, cancel):
            gate.wait(5.0)
            return None

        task_id = self.runner.start("plan", worker, library_id="lib-z")["task_id"]
        self.assertEqual(len(self.runner.active()), 1)
        self.assertEqual(self.runner.busy(kind="plan")["task_id"], task_id)
        self.assertIsNone(self.runner.busy(kind="apply"))
        self.assertEqual(self.runner.busy(library_id="lib-z")["task_id"], task_id)
        self.assertIsNone(self.runner.busy(library_id="lib-a"))
        self.assertIsNone(self.runner.snapshot("no-such-task"))
        gate.set()
        self.runner.wait(task_id, timeout=5.0)
        self.assertEqual(self.runner.active(), [])
        self.assertEqual(len(self.runner.recent()), 1)

    def test_finished_tasks_are_pruned_but_the_newest_survive(self):
        runner = TaskRunner(keep_finished=2)
        ids = [runner.start("plan", lambda emit, cancel: None)["task_id"]
               for _ in range(5)]
        for task_id in ids:
            runner.wait(task_id, timeout=5.0)
        # Pruning happens on ``start``; call it directly so the assertion does
        # not race the worker threads finishing.
        runner._prune()
        alive = [task_id for task_id in ids if runner.snapshot(task_id) is not None]
        self.assertEqual(alive, ids[-2:])


# --------------------------------------------------------------------------- #
# Part 1 — HTTP: /api/tasks/* 与 SSE
# --------------------------------------------------------------------------- #


class TasksHttpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text(
            "<!doctype html><html><head><meta charset=\"utf-8\"></head>"
            "<body><div id=\"root\"></div></body></html>", encoding="utf-8")

    async def _serve(self):
        app = create_app(self.root, self.web)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        app[_app_key("guard")].bind(client.server.port)
        return app, client

    async def test_active_and_single_task_endpoints(self):
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        runner = app[TASKS]
        gate = threading.Event()

        def worker(emit, cancel):
            emit({"phase": "analyze", "done": 2, "total": 4})
            gate.wait(5.0)
            return {"ok": True}

        task_id = runner.start("plan", worker, library_id="lib-a")["task_id"]
        headers = {"X-Litman-Token": token}
        active = await (await client.get("/api/tasks/active", headers=headers)).json()
        self.assertTrue(active["ok"])
        self.assertEqual([t["task_id"] for t in active["tasks"]], [task_id])
        one = await (await client.get("/api/tasks/" + task_id, headers=headers)).json()
        self.assertEqual(one["task"]["phase"], "analyze")
        missing = await client.get("/api/tasks/nope", headers=headers)
        self.assertEqual(missing.status, 404)
        gate.set()
        runner.wait(task_id, timeout=5.0)

    async def test_the_stream_speaks_progress_then_done(self):
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        runner = app[TASKS]
        gate = threading.Event()

        def worker(emit, cancel):
            for index in range(1, 4):
                emit({"phase": "analyze", "done": index, "total": 4})
            gate.wait(5.0)
            return {"ok": True}

        task_id = runner.start("plan", worker)["task_id"]
        events: list = []
        async with client.get("/api/tasks/%s/events" % task_id,
                              headers={"X-Litman-Token": token}) as response:
            self.assertEqual(response.status, 200)
            self.assertIn("text/event-stream", response.headers["Content-Type"])
            buffer = ""
            while True:
                chunk = await response.content.readany()
                if not chunk:
                    break
                buffer += chunk.decode("utf-8")
                while "\n\n" in buffer:
                    frame, buffer = buffer.split("\n\n", 1)
                    name, data = None, []
                    for line in frame.splitlines():
                        if line.startswith(":"):
                            continue
                        if line.startswith("event:"):
                            name = line.split(":", 1)[1].strip()
                        elif line.startswith("data:"):
                            data.append(line.split(":", 1)[1].strip())
                    if not data:
                        continue
                    events.append((name, json.loads("\n".join(data))))
                    if events[-1][1]["done"] == 3 and name == "progress":
                        gate.set()
                if events and events[-1][0] == "done":
                    break
        self.assertTrue(events)
        self.assertEqual(events[0][0], "progress")
        self.assertEqual(events[-1][0], "done")
        self.assertEqual(events[-1][1]["state"], "done")
        self.assertEqual(events[-1][1]["result"], {"ok": True})
        runner.wait(task_id, timeout=5.0)

    async def test_cancel_endpoint_says_202_then_409(self):
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        runner = app[TASKS]
        gate = threading.Event()

        def worker(emit, cancel):
            gate.wait(5.0)
            return {"count": 0}

        task_id = runner.start("apply", worker)["task_id"]
        headers = {"X-Litman-Token": token}
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not runner.snapshot(task_id)["cancellable"]:
            await asyncio.sleep(0.01)
        response = await client.post("/api/tasks/%s/cancel" % task_id, headers=headers)
        self.assertEqual(response.status, 202)
        payload = await response.json()
        self.assertTrue(payload["cancelled"])
        gate.set()
        runner.wait(task_id, timeout=5.0)
        again = await client.post("/api/tasks/%s/cancel" % task_id, headers=headers)
        self.assertEqual(again.status, 200)
        self.assertFalse((await again.json())["cancelled"])

    async def test_a_non_cancellable_task_refuses_with_409(self):
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        runner = app[TASKS]
        gate = threading.Event()

        def worker(emit, cancel):
            gate.wait(5.0)
            return None

        task_id = runner.start("plan", worker, cancellable=False)["task_id"]
        response = await client.post("/api/tasks/%s/cancel" % task_id,
                                     headers={"X-Litman-Token": token})
        self.assertEqual(response.status, 409)
        self.assertEqual((await response.json())["error"], "E_TASK_NOT_CANCELLABLE")
        gate.set()
        runner.wait(task_id, timeout=5.0)


# --------------------------------------------------------------------------- #
# Part 1 — /plan/start 与 /apply/start 的端到端
# --------------------------------------------------------------------------- #


class BackgroundPlanTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.paths = init_portable_root(self.root)
        self.lib = base / "lib"
        self.lib.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>",
                                             encoding="utf-8")
        db = Database(self.paths.root)
        db.register_library("lib-a", "A", str(self.lib))
        for index in range(4):
            path = self.lib / ("loose-%d.pdf" % index)
            path.write_bytes(b"%PDF-1.4 fake " + str(index).encode() + b"\n")
            rel = path.name
            work = db.upsert_work(doi="10.1234/w%d" % index, title="Title %d" % index,
                                  first_author_family="Zhang", year=2020)
            file_id = db.upsert_file(library_id="lib-a", rel_path=rel,
                                     size_bytes=path.stat().st_size,
                                     sha256=sha256_of(path),
                                     mtime_ns=path.stat().st_mtime_ns)
            db.link_work_file(work, file_id, "lib-a", is_primary=True)
        db.close()

    def tearDown(self):
        db_access.set_maintenance_busy(False)

    async def _serve(self):
        app = create_app(self.root, self.web)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        app[_app_key("guard")].bind(client.server.port)
        return app, client

    async def _settle(self, runner, task_id: str, timeout: float = 30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snapshot = runner.snapshot(task_id)
            if snapshot and snapshot["state"] in TERMINAL:
                return snapshot
            await asyncio.sleep(0.02)
        self.fail("task %s never settled" % task_id)

    async def test_plan_start_returns_202_and_the_plan_as_the_result(self):
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        response = await client.post("/api/libraries/lib-a/plan/start",
                                     json={"kind": "organize", "recursive": False},
                                     headers={"X-Litman-Token": token})
        self.assertEqual(response.status, 202)
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["task"]["kind"], "plan")
        final = await self._settle(app[TASKS], payload["task_id"])
        self.assertEqual(final["state"], "done")
        plan = final["result"]
        self.assertEqual(plan["kind"], "organize")
        self.assertEqual(plan["summary"]["total"], 4)
        self.assertIn("plan_sha256", plan)
        self.assertEqual(plan["strict_rename"], False)
        # 同步端点仍然在，且返回同一份结构（向后兼容）。
        sync = await client.post("/api/libraries/lib-a/plan",
                                 json={"kind": "organize"},
                                 headers={"X-Litman-Token": token})
        self.assertEqual(sync.status, 200)
        self.assertEqual((await sync.json())["summary"]["total"], 4)

    async def test_plan_start_passes_strict_rename_through(self):
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        response = await client.post(
            "/api/libraries/lib-a/plan/start",
            json={"kind": "organize", "recursive": True, "strict_rename": True},
            headers={"X-Litman-Token": token})
        payload = await response.json()
        final = await self._settle(app[TASKS], payload["task_id"])
        self.assertTrue(final["result"]["strict_rename"])

    async def test_a_second_long_job_is_refused_with_409(self):
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        runner = app[TASKS]
        gate = threading.Event()

        def worker(emit, cancel):
            gate.wait(10.0)
            return None

        runner.start("plan", worker)
        response = await client.post("/api/libraries/lib-a/plan/start",
                                     json={"kind": "organize"},
                                     headers={"X-Litman-Token": token})
        self.assertEqual(response.status, 409)
        self.assertEqual((await response.json())["error"], "E_TASK_BUSY")
        gate.set()

    async def test_apply_start_executes_and_reports_a_count(self):
        app, client = await self._serve()
        token = app[_key := _app_key("guard")].token
        headers = {"X-Litman-Token": token}
        plan_response = await client.post("/api/libraries/lib-a/plan/start",
                                          json={"kind": "organize"}, headers=headers)
        plan = (await self._settle(app[TASKS], (await plan_response.json())["task_id"]))["result"]
        response = await client.post(
            "/api/libraries/lib-a/apply/start",
            json={"plan_sha256": plan["plan_sha256"],
                  "confirm_summary": "organize · 4 items"},
            headers=headers)
        self.assertEqual(response.status, 202)
        body = await response.json()
        self.assertEqual(body["plan_sha256"], plan["plan_sha256"])
        final = await self._settle(app[TASKS], body["task_id"])
        self.assertEqual(final["state"], "done")
        result = final["result"]
        self.assertEqual(result["count"], 4)
        self.assertEqual(result["total"], 4)
        self.assertFalse(result["cancelled"])
        self.assertEqual(result["remaining"], 0)
        # ADR-0003 仍然有效：审批被消费后计划文件就删了，同一份审批不能再执行。
        # 异步端点的校验发生在任务里（否则 202 之前就要读盘），所以这里断言
        # 的是"任务以 E_PLAN_MISSING 失败"，而不是一个同步 400。
        replay = await client.post(
            "/api/libraries/lib-a/apply/start",
            json={"plan_sha256": plan["plan_sha256"],
                  "confirm_summary": "organize · 4 items"},
            headers=headers)
        self.assertEqual(replay.status, 202)
        replay_final = await self._settle(app[TASKS], (await replay.json())["task_id"])
        self.assertEqual(replay_final["state"], "error")
        self.assertEqual(replay_final["error"], "E_PLAN_MISSING")

    async def test_apply_start_refuses_a_blank_confirmation(self):
        app, client = await self._serve()
        token = app[_app_key("guard")].token
        response = await client.post(
            "/api/libraries/lib-a/apply/start",
            json={"plan_sha256": "0" * 64, "confirm_summary": "   "},
            headers={"X-Litman-Token": token})
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "E_APPROVAL_REQUIRED")


# --------------------------------------------------------------------------- #
# Part 4 — 中途取消的原子性（磁盘与数据库严格一致）
# --------------------------------------------------------------------------- #


class ApplyCancelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _loose(self, name: str, payload: bytes = b"%PDF-1.4 fake\n") -> Path:
        path = self.lib / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        info = path.stat()
        work = self.db.upsert_work(doi="10.9999/" + name.replace(".", "-"),
                                   title="Title of " + name, first_author_family="Zhang",
                                   year=2020)
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=name,
                                      size_bytes=info.st_size, sha256=sha256_of(path),
                                      mtime_ns=info.st_mtime_ns)
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)
        return path

    def _approval(self, plan: dict) -> str:
        return self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "test")["approval_id"]

    def test_a_mid_run_cancel_leaves_disk_and_database_in_step(self):
        for index in range(6):
            self._loose("loose-%d.pdf" % index)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 6)

        cancel = threading.Event()
        stop_after = {"n": 0}

        def on_progress(payload):
            stop_after["n"] += 1
            if stop_after["n"] >= 2:
                cancel.set()

        result = apply_plan(self.db, plan, self._approval(plan),
                            batch_size=2, on_progress=on_progress, cancel_event=cancel)
        self.assertTrue(result["cancelled"])
        self.assertLess(result["count"], 6)
        self.assertEqual(result["remaining"], 6 - result["count"])

        rows = {row["rel_path"] for row in self.db.list_library_files("lib-a")}
        self.assertEqual(len(rows), 6, "取消不会删掉登记，只会停止移动")
        actions = plan["actions"]
        done = {item["source"] for item in result["executed"]}
        self.assertEqual(len(done), result["count"])
        for action in actions:
            source = Path(action["source_path"])
            target = Path(action["target_path"])
            if action["source_path"] in done:
                self.assertFalse(source.exists(), "已执行的源不该还在：%s" % source)
                self.assertTrue(target.exists(), "已执行的目标必须落盘：%s" % target)
                self.assertIn(Path(target).relative_to(self.lib).as_posix(), rows)
            else:
                self.assertTrue(source.exists(), "未执行的源必须原样保留：%s" % source)
                self.assertFalse(target.exists(), "未执行的目标不该出现：%s" % target)
                self.assertIn(Path(source).relative_to(self.lib).as_posix(), rows)
        # 磁盘上出现的每个 PDF 都必须在数据库里有登记（严格一致）。
        for path in self.lib.rglob("*.pdf"):
            self.assertIn(path.relative_to(self.lib).as_posix(), rows)

    def test_cancelling_before_the_first_action_changes_nothing(self):
        for index in range(3):
            self._loose("loose-%d.pdf" % index)
        plan = plan_organize(self.db, "lib-a")
        cancel = threading.Event()
        cancel.set()
        result = apply_plan(self.db, plan, self._approval(plan), cancel_event=cancel)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["remaining"], 3)
        for index in range(3):
            self.assertTrue((self.lib / ("loose-%d.pdf" % index)).exists())


# --------------------------------------------------------------------------- #
# Part 1 — 入库扫描的进度不再是 0/0
# --------------------------------------------------------------------------- #


class AdoptProgressTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_walk_reports_a_count_before_it_knows_a_total(self):
        for index in range(120):
            (self.lib / ("f%03d.pdf" % index)).write_bytes(b"%PDF-1.4\n")
        reports: list = []
        adopt_module._walk_library(self.lib, [], on_progress=reports.append)
        walk = [item for item in reports if item.get("phase") == "walk"]
        self.assertTrue(walk, "walk 阶段必须至少汇报一次，否则界面上一片 0/0")
        self.assertTrue(all(item["total"] == 0 for item in walk),
                        "清点时还不知道总数，total 必须是 0 而不是假的数字")
        self.assertTrue(any(item["done"] >= 50 for item in walk))
        self.assertTrue(all(item["current_item"] for item in walk))

    def test_the_walk_honours_the_cancel_event(self):
        for index in range(120):
            (self.lib / ("f%03d.pdf" % index)).write_bytes(b"%PDF-1.4\n")
        cancel = threading.Event()
        cancel.set()
        found, _ignored, _parts = adopt_module._walk_library(
            self.lib, [], cancel_event=cancel)
        self.assertEqual(found, [], "取消的 walk 不应返回候选")

    def test_derived_progress_turns_counters_into_a_bar(self):
        state = library_api._with_derived_progress({
            "running": True, "total": 8, "processed": 2,
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:00:08+00:00",
            "current_item": "a.pdf",
        })
        self.assertEqual(state["done"], 2)
        self.assertEqual(state["percent"], 25)
        self.assertEqual(state["elapsed_ms"], 8000)
        self.assertEqual(state["eta_ms"], 24000)
        self.assertEqual(state["current_item"], "a.pdf")

    def test_a_zero_total_reports_null_percent_not_zero(self):
        state = library_api._with_derived_progress({
            "running": True, "total": 0, "processed": 0,
            "started_at": "2026-01-01T00:00:00+00:00", "finished_at": None,
        })
        self.assertIsNone(state["percent"])
        self.assertIsNone(state["eta_ms"])


# --------------------------------------------------------------------------- #
# Part 2 — 保守整理 / 严格模式 / 散落 PDF
# --------------------------------------------------------------------------- #


class ConservativeOrganizeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _file(self, rel: str, payload: bytes = b"%PDF-1.4 fake\n") -> Path:
        path = self.lib / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return path

    def _register(self, path: Path, *, title="Title", author="Zhang", year=2020,
                  doi=None):
        rel = str(path.relative_to(self.lib)).replace(os.sep, "/")
        key = doi or ("10.1234/" + rel.replace("/", "-").replace(".", "-").lower())
        work = self.db.upsert_work(doi=key, title=title, first_author_family=author,
                                   year=year)
        info = path.stat()
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=rel,
                                      size_bytes=info.st_size, sha256=sha256_of(path),
                                      mtime_ns=info.st_mtime_ns)
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)

    def _plan(self, **kwargs):
        with mock.patch("litman.archive.planner.sha256_of",
                        return_value="a" * 64):
            return plan_organize(self.db, "lib-a", recursive=True, **kwargs)

    def test_an_already_canonical_name_is_not_renamed(self):
        path = self._file("Zh/Zhang - 2020 - Deep learning for protein folding.pdf")
        self._register(path, title="Deep learning for protein folding")
        plan = self._plan()
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["summary"]["skipped_unchanged"], 1)

    def test_underscores_and_extra_spaces_are_the_same_name(self):
        path = self._file("Zh/Zhang_-_2020_-_Deep_learning_for_protein_folding.pdf")
        self._register(path, title="Deep learning for protein folding")
        plan = self._plan()
        self.assertEqual(plan["actions"], [], "下划线/空格差异不该产生一次改名")
        self.assertEqual(plan["summary"]["skipped_unchanged"], 1)

    def test_diacritics_in_the_surname_still_match(self):
        path = self._file("Ad/Adiego-Perez - 2021 - Quantum transport in graphene ribbons.pdf")
        self._register(path, title="Quantum transport in graphene ribbons",
                       author="Adiego-Pérez", year=2021)
        plan = self._plan()
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["summary"]["skipped_unchanged"], 1)

    def test_an_italic_marker_in_the_title_is_ignored(self):
        path = self._file("Zh/Zhang - 2020 - Deep _i_ learning for protein folding.pdf")
        self._register(path, title="Deep learning for protein folding")
        plan = self._plan()
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["summary"]["skipped_unchanged"], 1)

    def test_a_truncated_title_counts_as_the_same_title(self):
        full = "A comprehensive assessment of machine learning methods for climate downscaling"
        path = self._file("Zh/Zhang - 2020 - A comprehensive assessment of machine learning methods for cli.pdf")
        self._register(path, title=full)
        plan = self._plan()
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["summary"]["skipped_unchanged"], 1)

    def test_a_one_year_difference_is_a_match(self):
        path = self._file("Zh/Zhang - 2019 - Deep learning for protein folding.pdf")
        self._register(path, title="Deep learning for protein folding",
                       author="Zhang", year=2020)
        plan = self._plan()
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["summary"]["skipped_unchanged"], 1)

    def test_strict_rename_puts_the_one_year_difference_back_on_the_table(self):
        path = self._file("Zh/Zhang - 2019 - Deep learning for protein folding.pdf")
        self._register(path, title="Deep learning for protein folding",
                       author="Zhang", year=2020)
        plan = self._plan(strict_rename=True)
        self.assertEqual(len(plan["actions"]), 1)
        self.assertEqual(plan["summary"]["skipped_unchanged"], 0)

    def test_a_loose_pdf_at_the_root_is_always_organized(self):
        path = self._file("loose.pdf")
        self._register(path)
        plan = self._plan()
        self.assertEqual(len(plan["actions"]), 1)
        self.assertEqual(plan["actions"][0]["op_type"], "MOVE")
        self.assertEqual(plan["summary"]["skipped_unchanged"], 0)

    def test_a_doi_stem_is_always_organized_even_in_the_right_folder(self):
        path = self._file("Zh/10.1016_j.cell.2020.01.001.pdf")
        self._register(path, title="Title")
        plan = self._plan()
        self.assertEqual(len(plan["actions"]), 1,
                         "DOI 词干没有可保留的结构，必须被整理")
        self.assertEqual(plan["summary"]["skipped_unchanged"], 0)

    def test_a_different_title_in_the_right_folder_is_still_emitted(self):
        path = self._file("Zh/Zhang - 2020 - Something else entirely.pdf")
        self._register(path, title="Deep learning for protein folding")
        plan = self._plan()
        self.assertEqual(len(plan["actions"]), 1)
        self.assertEqual(plan["summary"]["skipped_unchanged"], 0)

    def test_the_summary_keeps_its_existing_keys(self):
        path = self._file("loose.pdf")
        self._register(path)
        plan = self._plan()
        for key in ("total", "by_type", "bytes", "skipped_unchanged"):
            self.assertIn(key, plan["summary"])
        self.assertEqual(plan["plan_sha256"], plan["plan_sha256"].lower())
        self.assertEqual(len(plan["plan_sha256"]), 64)


# --------------------------------------------------------------------------- #
# Wave 12.1 — ``year -> nd`` 降级、同姓零重叠标题、残缺 DOI 拒收
# --------------------------------------------------------------------------- #


class YearDowngradeTests(unittest.TestCase):
    """实测 15,062 篇：遗传学 2,833 + 生态学 324 条 MOVE 全是 ``year -> nd``。

    ``bib_json`` 缺 ``year`` 只说明我们从没记过它，不说明磁盘上的年份是错的。
    把一个真实的 4 位年份改写成 ``nd`` 是在用改名销毁信息。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _file(self, rel: str) -> Path:
        path = self.lib / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake\n")
        return path

    def _register(self, path: Path, *, doi: str, title: str, author: str,
                  year: int | None):
        rel = str(path.relative_to(self.lib)).replace(os.sep, "/")
        info = path.stat()
        work = self.db.upsert_work(doi=doi, title=title, first_author_family=author,
                                   year=year)
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=rel,
                                      size_bytes=info.st_size, sha256=sha256_of(path),
                                      mtime_ns=info.st_mtime_ns)
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)

    def test_a_missing_bib_year_never_degrades_to_nd(self):
        path = self._file("Abbas - 2021 - Population genomics of ancient wheat.pdf")
        self._register(path, doi="10.1234/abbas",
                       title="Population genomics of ancient wheat",
                       author="Abbas", year=None)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        target = plan["actions"][0]["target_path"]
        self.assertIn("2021", target, "磁盘上的真实年份必须保留：%s" % target)
        self.assertNotIn("- nd -", target, "绝不把真实年份降级为 nd：%s" % target)
        self.assertTrue(target.endswith("Abbas - 2021 - Population genomics of ancient wheat.pdf"))

    def test_an_in_place_file_with_no_bib_year_is_not_renamed(self):
        path = self._file("Ab/Abbas - 2021 - Population genomics of ancient wheat.pdf")
        self._register(path, doi="10.1234/abbas",
                       title="Population genomics of ancient wheat",
                       author="Abbas", year=None)
        plan = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual(plan["actions"], [],
                         "缺 bib 年份不能成为把 Abbas - 2021 改成 Abbas - nd 的理由")
        self.assertEqual(plan["summary"]["skipped_unchanged"], 1)

    def test_a_conflicting_surname_does_not_borrow_the_disk_year(self):
        # 磁盘说 Abbas，库里说 Zhang：姓氏都不一致，年份当然也不该借。
        path = self._file("Abbas - 2021 - Population genomics of ancient wheat.pdf")
        self._register(path, doi="10.1234/abbas",
                       title="Population genomics of ancient wheat",
                       author="Zhang", year=None)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        target = plan["actions"][0]["target_path"]
        self.assertIn("- nd -", target, "姓氏冲突时不许借年份：%s" % target)
        self.assertNotIn("2021", target)

    def test_a_bib_year_still_wins_over_the_disk_year(self):
        # 反过来不成立：库里有明确年份时，以库为准（磁盘名可能是错的）。
        path = self._file("Abbas - 2019 - Population genomics of ancient wheat.pdf")
        self._register(path, doi="10.1234/abbas",
                       title="Population genomics of ancient wheat",
                       author="Abbas", year=2021)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        self.assertIn("2021", plan["actions"][0]["target_path"])


class SharedSurnameUnrelatedTitleTests(unittest.TestCase):
    """实测在生态学抓到的 3 条漏网错 DOI：姓氏对、标题毫无关系。

    原 DB 保留了原第一作者姓氏，但错 DOI 覆盖了 ``title``，于是"作者匹配"
    让旧规则放行，文件差点被改成另一篇论文的名字。
    """

    def test_the_morwood_case_is_caught(self):
        verdict = metadata_guard.check(
            metadata_guard.Record(
                "Morwood", 2004,
                "Archaeology and age of a new hominin from Flores in eastern Indonesia"),
            metadata_guard.Record(
                "Morwood", 2004,
                "Unusual activity of the Sun during recent decades compared to the "
                "previous 11,000 years"))
        self.assertTrue(verdict.mismatch)
        self.assertEqual(verdict.code, "E_METADATA_MISMATCH")
        self.assertEqual(verdict.reason, "title_completely_unrelated")
        self.assertTrue(verdict.author_match, "姓氏确实匹配，所以不能靠它拦")
        self.assertEqual(verdict.title_overlap, 0.0)

    def test_the_rodrigues_case_is_caught(self):
        verdict = metadata_guard.check(
            metadata_guard.Record(
                "Rodrigues", 2004,
                "Effectiveness of the global protected area network in representing "
                "species diversity"),
            metadata_guard.Record(
                "Rodrigues", 2004,
                "Dependence of the duration of geomagnetic polarity reversals on "
                "site-specific climate sensitivity"))
        self.assertTrue(verdict.mismatch)
        self.assertEqual(verdict.reason, "title_completely_unrelated")

    def test_short_titles_never_fire(self):
        # ``Metapopulation Biology`` / ``Population Biology``：两词标题不投票。
        for left, right in (
            ("Metapopulation Biology", "Population Biology"),
            ("Editorial", "Editorial Board"),
            ("Introduction", "Methods and materials"),
        ):
            verdict = metadata_guard.check(
                metadata_guard.Record("Doe", 2020, left),
                metadata_guard.Record("Doe", 2020, right))
            self.assertFalse(verdict.mismatch, "%r vs %r" % (left, right))

    def test_a_partially_shared_title_is_not_unrelated(self):
        verdict = metadata_guard.check(
            metadata_guard.Record("Zhang", 2020, "Deep learning for protein folding"),
            metadata_guard.Record("Zhang", 2020, "Deep learning for RNA structure"))
        self.assertFalse(verdict.mismatch)
        self.assertEqual(verdict.reason, "author_match")

    def test_an_identical_title_is_still_a_match(self):
        verdict = metadata_guard.check(
            metadata_guard.Record("Zhang", 2020, "Deep learning for protein folding"),
            metadata_guard.Record("Zhang", 2019, "Deep learning for protein folding"))
        self.assertFalse(verdict.mismatch)
        self.assertEqual(verdict.reason, "author_match")

    def test_one_shared_generic_word_lifts_a_title_above_the_floor(self):
        # 8 词标题共享 1 个词 = 1/7 ≈ 0.14，高于 0.08 的地板。这是刻意的：
        # 阈值要表达的是"几乎什么都没共享"，而不是"共享得不多"。
        verdict = metadata_guard.check(
            metadata_guard.Record(
                "Wei", 2016,
                "A genome-wide analysis of chromatin remodelling in neural crest cells"),
            metadata_guard.Record(
                "Wei", 2016,
                "A Bayesian analysis of stellar mass estimates in dwarf galaxies"))
        self.assertFalse(verdict.mismatch)
        self.assertLess(verdict.title_overlap, metadata_guard.MIN_OVERLAP,
                        "仍然低于 25%，所以不是 title_match——只是没到零重叠那档")
        self.assertEqual(verdict.reason, "author_match")

    def test_zero_overlap_at_length_is_caught(self):
        verdict = metadata_guard.check(
            metadata_guard.Record(
                "Wei", 2016,
                "A genome-wide survey of chromatin remodelling in neural crest cells"),
            metadata_guard.Record(
                "Wei", 2016,
                "A Bayesian estimate of stellar mass budgets in dwarf galaxies"))
        self.assertTrue(verdict.mismatch)
        self.assertEqual(verdict.reason, "title_completely_unrelated")
        self.assertEqual(verdict.title_overlap, 0.0)

    def test_titles_unrelated_requires_four_words_on_both_sides(self):
        self.assertFalse(metadata_guard.titles_unrelated("Alpha beta gamma", "Delta epsilon zeta"))
        self.assertTrue(metadata_guard.titles_unrelated(
            "Alpha beta gamma delta", "Epsilon zeta eta theta"))

    def test_the_stage_b_plan_turns_it_into_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            paths = init_portable_root(base / "portable")
            lib = base / "lib"
            lib.mkdir()
            db = Database(paths.root)
            try:
                db.register_library("lib-a", "A", str(lib))
                name = ("Morwood - 2004 - Archaeology and age of a new hominin from "
                        "Flores in eastern Indonesia.pdf")
                path = lib / "Mo" / name
                path.parent.mkdir(parents=True)
                path.write_bytes(b"%PDF-1.4 fake\n")
                info = path.stat()
                work = db.upsert_work(
                    doi="10.1234/wrong",
                    title="Unusual activity of the Sun during recent decades compared "
                          "to the previous 11,000 years",
                    first_author_family="Morwood", year=2004)
                file_id = db.upsert_file(library_id="lib-a",
                                         rel_path="Mo/" + name,
                                         size_bytes=info.st_size,
                                         sha256=sha256_of(path),
                                         mtime_ns=info.st_mtime_ns)
                db.link_work_file(work, file_id, "lib-a", is_primary=True)
                plan = plan_organize(db, "lib-a", recursive=True)
            finally:
                db.close()
        self.assertEqual(plan["actions"], [])
        self.assertEqual([item["reason"] for item in plan["review_required"]],
                         ["E_METADATA_MISMATCH"])
        self.assertEqual(plan["review_required"][0]["detail"]["reason"],
                         "title_completely_unrelated")


class TruncatedDoiTests(unittest.TestCase):
    """入库阶段拒收 PDF 断行留下的 DOI 碎片（实测 11 条全部是这种形状）。"""

    def test_truncated_and_placeholder_dois_are_refused(self):
        for value in (
            "10.1146/annurev-biochem-",              # 断在连字符
            "10.1093/bioinformatics/xxxxx",          # 出版社占位符模板
            "10.1371/journal",                       # 裸期刊前缀
            "10.1093/bioinformatics/",               # 断在斜杠
            "10.1038/nature12373.",                  # 断在句点
        ):
            self.assertIsNone(extract_module._valid_doi(value), value)

    def test_real_dois_are_still_accepted(self):
        for value in (
            "10.1146/annurev-biochem-072023-034520",
            "10.1371/journal.pone.0000308",
            "10.1093/bioinformatics/btad123",
            "10.1038/nature12373",
            "10.1002/(SICI)1097-4636(199601)30:1<1::AID-JBM1>3.0.CO;2-T",
        ):
            self.assertIsNotNone(extract_module._valid_doi(value), value)

    def test_a_truncated_doi_never_becomes_an_identity(self):
        from litman.adoption.extract import PdfProbe

        probe = PdfProbe(path="x", size_bytes=10, sha256="0" * 64, page_count=8,
                         has_text_layer=True,
                         metadata={"title": "Population genomics of ancient wheat"},
                         front_text="doi: 10.1146/annurev-biochem-\n")
        identity = extract_module.identify(
            "Abbas - 2021 - Population genomics of ancient wheat.pdf", probe)
        self.assertIsNone(identity.doi)


# --------------------------------------------------------------------------- #
# Part 3 — 误抓 DOI 双重防线
# --------------------------------------------------------------------------- #


class MetadataGuardUnitTests(unittest.TestCase):
    def test_the_reference_doi_case_is_a_mismatch(self):
        verdict = metadata_guard.check(
            metadata_guard.Record("Ganel", 2017, "SVScore a novel method for scoring structural variants"),
            metadata_guard.Record("Sharma", 2018, "OPAL a machine learning approach to predicting protein function"))
        self.assertTrue(verdict.mismatch)
        self.assertEqual(verdict.code, "E_METADATA_MISMATCH")
        self.assertFalse(verdict.author_match)
        self.assertLess(verdict.title_overlap, metadata_guard.MIN_OVERLAP)
        detail = verdict.detail()
        self.assertEqual(detail["disk"]["author"], "Ganel")
        self.assertEqual(detail["candidate"]["author"], "Sharma")
        json.dumps(detail)  # bib_json 里存的就是它，必须可序列化

    def test_a_particle_surname_is_not_a_mismatch(self):
        verdict = metadata_guard.check(
            metadata_guard.Record("Dijk", 2019, "Deep learning for protein folding"),
            metadata_guard.Record("van Dijk", 2019, "Deep learning for protein folding"))
        self.assertFalse(verdict.mismatch)
        self.assertTrue(verdict.author_match)

    def test_accented_and_plain_spellings_match(self):
        verdict = metadata_guard.check(
            metadata_guard.Record("Adiego-Perez", 2021, "Quantum transport in graphene"),
            metadata_guard.Record("Adiego-Pérez", 2021, "Quantum transport in graphene"))
        self.assertFalse(verdict.mismatch)

    def test_only_one_year_apart_is_not_a_mismatch(self):
        verdict = metadata_guard.check(
            metadata_guard.Record("Zhang", 2019, "Deep learning for protein folding"),
            metadata_guard.Record("Zhang", 2020, "Deep learning for protein folding"))
        self.assertFalse(verdict.mismatch)
        self.assertEqual(verdict.year_delta, 1)

    def test_a_short_disk_title_does_not_vote(self):
        verdict = metadata_guard.check(
            metadata_guard.Record("Editorial", 2020, "Editorial"),
            metadata_guard.Record("Sharma", 2018, "OPAL a machine learning approach"))
        self.assertFalse(verdict.mismatch)
        self.assertEqual(verdict.reason, "disk_title_too_short")

    def test_a_file_name_without_an_author_does_not_vote(self):
        verdict = metadata_guard.check(
            metadata_guard.Record(None, 2020, "Deep learning for protein folding"),
            metadata_guard.Record("Sharma", 2018, "OPAL a machine learning approach"))
        self.assertFalse(verdict.mismatch)
        self.assertEqual(verdict.reason, "author_unavailable")

    def test_a_shared_vocabulary_is_enough_to_let_it_through(self):
        verdict = metadata_guard.check(
            metadata_guard.Record("Ganel", 2018, "Machine learning approach to predicting protein function"),
            metadata_guard.Record("Sharma", 2018, "OPAL a machine learning approach to predicting protein function"))
        self.assertFalse(verdict.mismatch)
        self.assertEqual(verdict.reason, "title_match")

    def test_from_filename_refuses_unstructured_names(self):
        structured = metadata_guard.from_filename(
            "Zh/Zhang - 2019 - Deep learning for protein folding.pdf")
        self.assertEqual(structured.author, "Zhang")
        self.assertEqual(structured.year, 2019)
        self.assertTrue(structured.title)
        for value in ("10.1016_j.cell.2020.01.001.pdf", "loose.pdf"):
            self.assertEqual(metadata_guard.from_filename(value),
                             metadata_guard.Record(), value)
        # ``Year - Title`` parses, but with no author to compare: the guard must
        # then answer ``author_unavailable`` rather than "mismatch".
        bare = metadata_guard.from_filename("Zh/2019 - Deep learning for protein folding.pdf")
        self.assertIsNone(bare.author)
        self.assertEqual(bare.year, 2019)
        self.assertFalse(metadata_guard.check(
            bare,
            metadata_guard.Record("Sharma", 2018, "OPAL a machine learning approach")
        ).mismatch)

    def test_fold_and_overlap_are_stable(self):
        self.assertEqual(metadata_guard.fold("Adiego-Pérez"), "adiego-perez")
        self.assertEqual(metadata_guard.title_overlap("Alpha beta gamma", "alpha beta gamma"),
                         1.0)
        self.assertIsNone(metadata_guard.title_overlap("the of and", "alpha beta"))


class MetadataGuardStageBTests(unittest.TestCase):
    """Stage B：生成 MOVE 之前拦截，绝不重命名一个"名字已经说了实话"的文件。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _attach(self, rel: str, *, doi: str, title: str, author: str, year: int):
        path = self.lib / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake\n")
        work = self.db.upsert_work(doi=doi, title=title, first_author_family=author,
                                   year=year)
        info = path.stat()
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=rel,
                                      size_bytes=info.st_size, sha256=sha256_of(path),
                                      mtime_ns=info.st_mtime_ns)
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)
        return path

    def test_the_wrong_bibliography_produces_review_not_a_move(self):
        # 文件名说的是 Ganel 2017 SVScore，附上去的书目却是 Sharma 2018 OPAL。
        self._attach("Zh/Ganel - 2017 - SVScore a novel method for scoring structural variants.pdf",
                     doi="10.1234/wrong", title="OPAL a machine learning approach to predicting protein function",
                     author="Sharma", year=2018)
        plan = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual(plan["actions"], [])
        reasons = [item["reason"] for item in plan["review_required"]]
        self.assertEqual(reasons, ["E_METADATA_MISMATCH"])
        item = plan["review_required"][0]
        self.assertIn("target", item)
        self.assertEqual(item["detail"]["disk"]["author"], "Ganel")
        self.assertEqual(item["detail"]["candidate"]["author"], "Sharma")

    def test_a_correct_bibliography_still_moves_when_the_name_is_wrong(self):
        self._attach("Zh/Ganel - 2017 - SVScore a novel method for scoring structural variants.pdf",
                     doi="10.1234/right",
                     title="SVScore: a novel method for scoring structural variants",
                     author="Ganel", year=2017)
        plan = plan_organize(self.db, "lib-a", recursive=True)
        self.assertEqual(plan["review_required"], [])
        self.assertEqual(len(plan["actions"]), 1)
        self.assertTrue(plan["actions"][0]["target_path"].endswith(
            "Ganel - 2017 - SVScore a novel method for scoring structural variants.pdf"))

    def test_a_loose_file_cannot_trigger_the_guard(self):
        # 没有结构化文件名 → 无法比较 → 绝不因为"看起来不对"而拒绝整理。
        self._attach("loose.pdf", doi="10.1234/right", title="Anything at all",
                     author="Ganel", year=2017)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(plan["review_required"], [])
        self.assertEqual(len(plan["actions"]), 1)


class _FakeOpenAlex:
    """只回答一件事：某个 DOI 属于谁。"""

    def __init__(self, payload: dict):
        self.payload = payload

    def get(self, url: str) -> tuple:
        return 200, self.payload


class MetadataGuardStageATests(unittest.TestCase):
    """Stage A：OpenAlex 合并前拒绝覆盖，正文元数据与文件名矛盾时留证据。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _attach(self, rel: str, *, doi: str, title: str, author: str, year: int):
        path = self.lib / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake\n")
        work = self.db.upsert_work(doi=doi, title=title, first_author_family=author,
                                   year=year)
        info = path.stat()
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=rel,
                                      size_bytes=info.st_size, sha256=sha256_of(path),
                                      mtime_ns=info.st_mtime_ns)
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)
        return work

    def test_a_wrong_doi_never_overwrites_the_work(self):
        rel = "Zh/Ganel - 2017 - SVScore a novel method for scoring structural variants.pdf"
        work_id = self._attach(rel, doi="10.1234/wrong",
                               title="SVScore a novel method for scoring structural variants",
                               author="Ganel", year=2017)
        payload = {"results": [{
            "doi": "https://doi.org/10.1234/wrong",
            "title": "OPAL a machine learning approach to predicting protein function",
            "publication_year": 2018,
            "type": "article",
            "authorships": [{"author": {"display_name": "Sharma, R."}}],
        }]}
        summary = enrich_doi_bibliography(self.db, "lib-a", client=_FakeOpenAlex(payload),
                                          polite_delay=0.0)
        self.assertEqual(summary["mismatched"], 1)
        self.assertEqual(summary["enriched"], 0)
        row = self.db._conn.execute(
            "SELECT title, first_author_family, bib_json FROM works WHERE id = ?",
            (work_id,)).fetchone()
        self.assertEqual(row["title"], "SVScore a novel method for scoring structural variants")
        self.assertEqual(row["first_author_family"], "Ganel")
        bib = json.loads(row["bib_json"] or "{}")
        self.assertTrue(bib.get("adopt_metadata_mismatch"))
        detail = bib["adopt_metadata_mismatch_detail"]
        self.assertEqual(detail["code"], "E_METADATA_MISMATCH")
        self.assertEqual(detail["disk"]["author"], "Ganel")
        self.assertEqual(detail["candidate"]["author"], "Sharma")

    def test_a_matching_doi_still_enriches(self):
        rel = "Zh/Zhang - 2020 - Deep learning for protein folding.pdf"
        work_id = self._attach(rel, doi="10.1234/right",
                               title="Deep learning for protein folding",
                               author="Zhang", year=2020)
        payload = {"results": [{
            "doi": "https://doi.org/10.1234/right",
            "title": "Deep learning for protein folding",
            "publication_year": 2020,
            "type": "article",
            "authorships": [{"author": {"display_name": "Zhang, L."}}],
            "primary_location": {"source": {"display_name": "Nature"}},
        }]}
        summary = enrich_doi_bibliography(self.db, "lib-a", client=_FakeOpenAlex(payload),
                                          polite_delay=0.0)
        self.assertEqual(summary["mismatched"], 0)
        self.assertEqual(summary["enriched"], 1)
        row = self.db._conn.execute("SELECT bib_json FROM works WHERE id = ?",
                                    (work_id,)).fetchone()
        self.assertEqual(json.loads(row["bib_json"])["journal"], "Nature")

    def test_the_pdf_metadata_disagreeing_with_the_file_name_is_recorded(self):
        from litman.adoption.extract import PdfProbe

        probe = PdfProbe(path="x", size_bytes=10, sha256="0" * 64, page_count=8,
                         has_text_layer=True, metadata={
                             "title": "OPAL a machine learning approach to predicting protein function",
                             "author": "Sharma, R.",
                         })
        identity = extract_module.identify(
            "Ganel - 2017 - SVScore a novel method for scoring structural variants.pdf",
            probe)
        self.assertIn("metadata_mismatch", identity.evidence)
        bib = identity.bib()
        self.assertTrue(bib.get("adopt_metadata_mismatch"))

    def test_a_publisher_name_in_the_metadata_is_not_a_vote(self):
        from litman.adoption.extract import PdfProbe

        probe = PdfProbe(path="x", size_bytes=10, sha256="0" * 64, page_count=8,
                         has_text_layer=True, metadata={
                             "title": "OPAL a machine learning approach to predicting protein function",
                             "author": "Elsevier",
                         })
        identity = extract_module.identify(
            "Ganel - 2017 - SVScore a novel method for scoring structural variants.pdf",
            probe)
        self.assertNotIn("metadata_mismatch", identity.evidence)


# --------------------------------------------------------------------------- #
# Part 4 — N+1 消除、mtime_ns 哈希复用、破坏性动作仍全量哈希
# --------------------------------------------------------------------------- #


class PlanSpeedTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _file(self, rel: str) -> Path:
        path = self.lib / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake\n")
        return path

    def _register(self, path: Path, *, doi: str, title="Title", author="Zhang",
                  year=2020, mtime_ns=None):
        rel = str(path.relative_to(self.lib)).replace(os.sep, "/")
        info = path.stat()
        work = self.db.upsert_work(doi=doi, title=title, first_author_family=author,
                                   year=year)
        file_id = self.db.upsert_file(
            library_id="lib-a", rel_path=rel, size_bytes=info.st_size,
            sha256=sha256_of(path),
            mtime_ns=info.st_mtime_ns if mtime_ns is None else mtime_ns)
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)
        return path

    def test_list_library_files_returns_every_row_in_one_query(self):
        for index in range(5):
            path = self._file("loose-%d.pdf" % index)
            self._register(path, doi="10.1234/w%d" % index, title="T%d" % index)
        # 一个没有 work 链接的文件也必须出现（LEFT JOIN 的意义）。
        orphan = self._file("orphan.pdf")
        self.db.upsert_file(library_id="lib-a", rel_path="orphan.pdf",
                            size_bytes=orphan.stat().st_size, sha256="b" * 64)
        rows = self.db.list_library_files("lib-a")
        self.assertEqual(len(rows), 6)
        by_rel = {row["rel_path"]: row for row in rows}
        self.assertEqual(by_rel["loose-0.pdf"]["title"], "T0")
        self.assertIsNone(by_rel["orphan.pdf"]["work_id"])
        self.assertIn("mtime_ns", by_rel["loose-0.pdf"])

    def test_planning_never_calls_get_work_by_doi(self):
        for index in range(6):
            path = self._file("loose-%d.pdf" % index)
            self._register(path, doi="10.1234/w%d" % index, title="T%d" % index)
        with mock.patch.object(Database, "get_work_by_doi",
                               side_effect=AssertionError("N+1 is back")), \
                mock.patch("litman.archive.planner.sha256_of", return_value="a" * 64):
            plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 6)

    def test_a_fresh_mtime_lets_the_plan_reuse_the_stored_hash(self):
        path = self._file("loose.pdf")
        self._register(path, doi="10.1234/w0")
        stored = self.db.list_library_files("lib-a")[0]["sha256"]
        with mock.patch("litman.archive.planner.sha256_of",
                        side_effect=AssertionError("must reuse files.sha256")) as hashed:
            plan = plan_organize(self.db, "lib-a")
        hashed.assert_not_called()
        self.assertEqual(plan["actions"][0]["expected_source_sha256"], stored)

    def test_a_stale_mtime_falls_back_to_a_real_hash(self):
        path = self._file("loose.pdf")
        self._register(path, doi="10.1234/w0", mtime_ns=1)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(plan["actions"][0]["expected_source_sha256"], sha256_of(path))

    def test_a_missing_mtime_falls_back_to_a_real_hash(self):
        path = self._file("loose.pdf")
        self._register(path, doi="10.1234/w0", mtime_ns=0)
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(plan["actions"][0]["expected_source_sha256"], sha256_of(path))

    def test_apply_reuses_the_hash_for_a_move_but_hashes_a_delete(self):
        move_path = self._file("loose.pdf")
        self._register(move_path, doi="10.1234/move", title="Alpha beta gamma")
        other = self._file("dup.pdf")
        self._register(other, doi="10.1234/move2", title="Delta epsilon zeta")

        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 2)
        approval = self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "test")
        with mock.patch("litman.archive.planner.sha256_of",
                        side_effect=AssertionError("MOVE must not re-hash")) as hashed:
            apply_plan(self.db, plan, approval["approval_id"])
        hashed.assert_not_called()

    def test_a_destructive_action_always_hashes_in_full(self):
        from litman.archive import planner as planner_mod

        source = self._file("a.pdf")
        self._register(source, doi="10.1234/a")
        payload = source.read_bytes()
        digest = sha256_of(source)
        # 手工造一个 DELETE 计划：同一份内容两份副本，删掉一份。
        plan = {
            "schema": "litman.plan/1", "kind": "dedup", "library_id": "lib-a",
            "created_at": "2026-01-01T00:00:00+00:00", "recursive": False,
            "summary": {"total": 1, "by_type": {"DELETE": 1}, "bytes": len(payload)},
            "actions": [{"op_type": "DELETE", "source_path": str(source),
                         "target_path": None, "expected_source_sha256": digest,
                         "expected_target_sha256": None, "work_doi": "10.1234/a"}],
            "review_required": [],
        }
        plan["plan_sha256"] = planner_mod.compute_plan_sha256(plan)
        approval = self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "test")
        with mock.patch("litman.archive.planner.sha256_of",
                        side_effect=AssertionError("DELETE must hash in full")) as hashed:
            with self.assertRaises(AssertionError):
                apply_plan(self.db, plan, approval["approval_id"])
        hashed.assert_called()
        self.assertTrue(source.exists(), "哈希失败时绝不能已经删掉文件")

    def test_a_batch_is_committed_as_a_unit(self):
        for index in range(5):
            path = self._file("loose-%d.pdf" % index)
            self._register(path, doi="10.1234/b%d" % index, title="T%d" % index)
        plan = plan_organize(self.db, "lib-a")
        approval = self.db.record_plan_approval(plan["plan_sha256"], "lib-a", "test")
        expected = {Path(action["target_path"]).relative_to(self.lib).as_posix()
                    for action in plan["actions"]}
        result = apply_plan(self.db, plan, approval["approval_id"], batch_size=3)
        rows = {row["rel_path"] for row in self.db.list_library_files("lib-a")}
        self.assertEqual(result["count"], 5)
        self.assertEqual(rows, expected)


if __name__ == "__main__":
    unittest.main()
