"""V3.5 Wave 23：任务暂停/继续、批量多文件发现、合并去重与异步发现端点。

五部分各守一条底线：

1. **暂停不是终止**：``paused`` 不在 ``TERMINAL`` 里，SSE 仍推 ``progress``；
   暂停中的任务被取消时必须**立刻**醒来，且 ``eta_ms`` 立刻变成 ``None``。
2. **向后兼容不可协商**：``start()`` 的 ``pausable`` 默认 ``False``，所有既有的
   ``worker(emit, cancel)`` 两参调用一行不改地继续工作。
3. **批量发现只认确定性顺序**：文件按相对路径排序；结果按下标落库，重跑一致。
4. **合并去重不编造**：有 DOI 才折叠，状态高者为准，空字段才补；每行都能被
   ``BibRecord.from_dict`` 原样读回。
5. **异步端点不留垃圾**：上传的暂存文件在任务收尾（含取消/失败）时删干净，
   且整条链路不碰数据库锁。

全程离线：批量输入一律是 DOI 文本，发现走 ``offline=True``，不联网。
"""

from __future__ import annotations

import asyncio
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

from aiohttp import ClientSession, FormData  # noqa: E402

from litman.discovery.bib_record import BibRecord  # noqa: E402
from litman.pipeline.orchestrator import (  # noqa: E402
    BATCH_SUFFIXES,
    MAX_BATCH_FILES,
    DiscoveryResult,
    collect_batch_files,
    merge_discovery_records,
    run_discovery_batch,
)
from litman.portable import PortableError, init_portable_root  # noqa: E402
from litman.server.app import start_server  # noqa: E402
from litman.server.task_runner import (  # noqa: E402
    TASKS,
    TERMINAL,
    STATES,
    TaskRunner,
)

TOKEN_HEADER = "X-Litman-Token"


def confirmed(doi: str, title: str = "", **extra) -> dict:
    payload = {"doi": doi, "title": title, "confirmation_status": "confirmed",
               "decided_by": "direct_doi", "source": "direct_doi", "tier": "DIRECT"}
    payload.update(extra)
    return payload


def record(**fields) -> BibRecord:
    fields.setdefault("confirmation_status", "review")
    return BibRecord(**fields)


def wait_terminal(runner: TaskRunner, task_id: str, timeout: float = 8.0) -> dict | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = runner.snapshot(task_id)
        if snapshot is None or snapshot["state"] in TERMINAL:
            return snapshot
        time.sleep(0.01)
    return runner.snapshot(task_id)


def wait_for(predicate, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


# --------------------------------------------------------------------------- #
# Part 1 — TaskRunner：暂停 / 继续 / 取消 / 元数据
# --------------------------------------------------------------------------- #


class TaskRunnerPauseTests(unittest.TestCase):
    def setUp(self):
        self.runner = TaskRunner(poll_seconds=0.01, heartbeat_seconds=0.05)
        self.gate = threading.Event()

    def test_paused_is_a_state_but_not_terminal(self):
        self.assertIn("paused", STATES)
        self.assertNotIn("paused", TERMINAL)

    def test_two_argument_workers_still_work(self):
        """既有的两参 worker 是这份改动唯一的兼容红线。"""
        def worker(emit, cancel):
            emit({"done": 1, "total": 1})
            return {"ok": True}

        snapshot = self.runner.start("legacy", worker)
        final = wait_terminal(self.runner, snapshot["task_id"])
        self.assertEqual(final["state"], "done")
        self.assertEqual(final["result"], {"ok": True})
        self.assertFalse(final["pausable"])
        self.assertFalse(self.runner.pause(snapshot["task_id"]))

    def test_pause_blocks_the_worker_and_resume_lets_it_finish(self):
        steps: list = []
        entered = threading.Event()

        def worker(emit, cancel, wait_if_paused):
            for index in range(4):
                if not wait_if_paused():
                    return {"stopped": index}
                steps.append(index)
                entered.set()
                emit({"done": index + 1, "total": 4})
                time.sleep(0.05)
            return {"stopped": None}

        snapshot = self.runner.start("pausable", worker, total=4, pausable=True)
        task_id = snapshot["task_id"]
        self.assertTrue(entered.wait(5.0))
        self.assertTrue(self.runner.pause(task_id))

        paused = self.runner.snapshot(task_id)
        self.assertEqual(paused["state"], "paused")
        self.assertTrue(paused["paused"])
        self.assertTrue(paused["pausable"])
        self.assertFalse(paused["cancelled"])
        frozen = list(steps)
        time.sleep(0.2)
        self.assertEqual(steps, frozen, "a paused worker must not advance")
        self.assertFalse(self.runner.pause(task_id), "pause is not re-entrant")

        self.assertTrue(self.runner.resume(task_id))
        self.assertEqual(self.runner.snapshot(task_id)["state"], "running")
        self.assertFalse(self.runner.resume(task_id), "resume needs a paused task")

        final = wait_terminal(self.runner, task_id)
        self.assertEqual(final["state"], "done")
        self.assertEqual(final["result"], {"stopped": None})
        self.assertEqual(final["done"], 4)
        self.assertFalse(final["pausable"], "pausable turns off once terminal")

    def test_cancel_wakes_a_paused_worker_immediately(self):
        entered = threading.Event()

        def worker(emit, cancel, wait_if_paused):
            for index in range(400):
                emit({"done": index + 1, "total": 400})
                entered.set()
                time.sleep(0.02)
                if not wait_if_paused():
                    return {"partial": index + 1}
            return {"partial": 400}

        snapshot = self.runner.start("cancellable", worker, total=400, pausable=True)
        task_id = snapshot["task_id"]
        self.assertTrue(entered.wait(5.0))
        self.assertTrue(self.runner.pause(task_id))
        self.assertEqual(self.runner.snapshot(task_id)["state"], "paused")

        started = time.monotonic()
        self.assertTrue(self.runner.cancel(task_id))
        final = wait_terminal(self.runner, task_id, timeout=3.0)
        self.assertLess(time.monotonic() - started, 2.0,
                        "cancel must not wait for a resume that never comes")
        self.assertEqual(final["state"], "cancelled")
        self.assertTrue(final["cancelled"])
        self.assertIsInstance(final["result"], dict)
        self.assertIn("partial", final["result"],
                      "a cancelled worker keeps the partial payload it returned")
        self.assertIsNone(final["eta_ms"])

    def test_partial_result_survives_a_worker_that_stops_itself(self):
        def worker(emit, cancel, wait_if_paused):
            emit({"done": 1, "total": 2})
            cancel.set()
            return {"records": ["partial"], "cancelled": True}

        snapshot = self.runner.start("self-stop", worker, pausable=True)
        final = wait_terminal(self.runner, snapshot["task_id"])
        self.assertEqual(final["state"], "cancelled")
        self.assertEqual(final["result"]["records"], ["partial"])

    def test_eta_disappears_the_moment_cancel_is_requested(self):
        gate = threading.Event()
        entered = threading.Event()

        def worker(emit, cancel, wait_if_paused):
            emit({"done": 1, "total": 10})
            entered.set()
            gate.wait(5.0)
            return {}

        snapshot = self.runner.start("eta", worker, total=10, pausable=True)
        task_id = snapshot["task_id"]
        self.assertTrue(entered.wait(5.0))
        self.assertIsNotNone(wait_eta(self.runner, task_id))
        self.assertTrue(self.runner.cancel(task_id))
        self.assertIsNone(self.runner.snapshot(task_id)["eta_ms"])
        gate.set()
        wait_terminal(self.runner, task_id)

    def test_meta_is_shallow_merged_and_exposed(self):
        gate = threading.Event()
        snapshot = self.runner.start("meta", lambda emit, cancel: gate.wait(5.0))
        task_id = snapshot["task_id"]
        try:
            self.runner.update(task_id, meta={"file_index": 1, "file_name": "a.pdf"})
            self.runner.update(task_id, meta={"file_index": 2}, phase="resolve")
            current = self.runner.snapshot(task_id)
            self.assertEqual(current["meta"], {"file_index": 2, "file_name": "a.pdf"},
                             "meta is merged, not replaced")
            self.assertEqual(current["phase"], "resolve")
        finally:
            gate.set()
            wait_terminal(self.runner, task_id)


def wait_eta(runner: TaskRunner, task_id: str, timeout: float = 3.0):
    """ETA is only computed once ``done > 0``; poll for the first non-null value."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        eta = runner.snapshot(task_id)["eta_ms"]
        if eta is not None:
            return eta
        time.sleep(0.01)
    return None


# --------------------------------------------------------------------------- #
# Part 2 — collect_batch_files
# --------------------------------------------------------------------------- #


class CollectBatchFilesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_flat_scan_is_sorted_and_filtered(self):
        for name in ("b.pdf", "a.txt", "c.json", "skip.exe", "cover.png"):
            (self.root / name).write_text("x", encoding="utf-8")
        (self.root / "nested").mkdir()
        (self.root / "nested" / "d.pdf").write_text("x", encoding="utf-8")

        found = collect_batch_files(self.root)
        self.assertEqual([path.name for path in found], ["a.txt", "b.pdf", "c.json"])
        self.assertEqual(collect_batch_files(self.root), found, "order must be stable")
        self.assertTrue(all(path.suffix.lower() in BATCH_SUFFIXES for path in found))

    def test_recursive_scan_uses_relative_posix_order(self):
        (self.root / "sub").mkdir()
        (self.root / "sub" / "z.pdf").write_text("x", encoding="utf-8")
        (self.root / "a.pdf").write_text("x", encoding="utf-8")
        found = collect_batch_files(self.root, recursive=True)
        self.assertEqual([path.relative_to(self.root).as_posix() for path in found],
                         ["a.pdf", "sub/z.pdf"])

    def test_empty_folder_and_missing_folder_are_distinct_codes(self):
        with self.assertRaises(PortableError) as caught:
            collect_batch_files(self.root)
        self.assertEqual(caught.exception.code, "E_BATCH_EMPTY")

        with self.assertRaises(PortableError) as caught:
            collect_batch_files(self.root / "nope")
        self.assertEqual(caught.exception.code, "E_BATCH_PATH")

    def test_cap_is_reported_with_both_numbers(self):
        """超限文案在 Wave 33A 改了措辞，但仍是"两个数字 + 同一个错误码"。

        旧断言钉的是 ``"4 > 3"`` 这个裸不等式：用户看到它只知道"多了"，不知道
        上限是什么、下一步该做什么。Wave 33A 把 detail 换成中文整句
        （``MAX_BATCH_FILES`` 也从 50 提到 2000），所以这条断言跟着改；
        ``E_BATCH_TOO_MANY`` 与"数字必须都在"这两点一个字没松。
        """
        for index in range(4):
            (self.root / ("p%d.txt" % index)).write_text("x", encoding="utf-8")
        with self.assertRaises(PortableError) as caught:
            collect_batch_files(self.root, max_files=3)
        self.assertEqual(caught.exception.code, "E_BATCH_TOO_MANY")
        self.assertIn("3", caught.exception.detail)
        self.assertIn("4", caught.exception.detail)
        self.assertIn("一次最多解析", caught.exception.detail)
        self.assertEqual(len(collect_batch_files(self.root, max_files=4)), 4)
        # V4.0 Wave 33A：上限从 50 提到 2000——每份文件解析完就落盘，前端按会话
        # 分页翻，不再需要"一眼看完"这种人为的规模闸门。
        self.assertEqual(MAX_BATCH_FILES, 2000)


# --------------------------------------------------------------------------- #
# Part 3 — merge_discovery_records
# --------------------------------------------------------------------------- #


class MergeDiscoveryRecordsTests(unittest.TestCase):
    def test_doi_duplicates_collapse_and_richer_metadata_wins(self):
        batches = [
            {"source_name": "a.pdf", "records": [
                {"doi": "10.1/ABC", "title": "", "confirmation_status": "review",
                 "tier": "A", "decided_by": "auto", "year": 2020, "journal": ""},
            ]},
            {"source_name": "b.pdf", "records": [
                {"doi": "https://doi.org/10.1/abc", "title": "Real title",
                 "confirmation_status": "confirmed", "tier": "DIRECT",
                 "decided_by": "direct_doi", "journal": "Nature", "volume": "3"},
            ]},
        ]
        rows, warnings = merge_discovery_records(batches)
        self.assertEqual(warnings, [])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["doi"], "10.1/abc")
        self.assertEqual(row["row_id"], "r0001")
        self.assertEqual(row["confirmation_status"], "confirmed")
        self.assertEqual(row["tier"], "DIRECT")
        self.assertEqual(row["decided_by"], "direct_doi")
        self.assertEqual(row["title"], "Real title", "filled from the richer copy")
        self.assertEqual(row["year"], 2020, "filled from the weaker copy")
        self.assertEqual(row["sources"], ["a.pdf", "b.pdf"])
        self.assertEqual(row["source_count"], 2)
        self.assertEqual(row["candidates"], [], "only review rows carry candidates")
        self.assertEqual(row["script_note"], "")

    def test_status_beats_tier_and_fill_only_touches_empty_fields(self):
        batches = [
            {"source_name": "a.pdf", "records": [
                {"doi": "10.1/x", "title": "First", "confirmation_status": "confirmed",
                 "tier": "C", "pages": "1-9"},
            ]},
            {"source_name": "b.pdf", "records": [
                {"doi": "10.1/x", "title": "Second", "confirmation_status": "review",
                 "tier": "DIRECT", "pages": "9-1"},
            ]},
        ]
        rows, _warnings = merge_discovery_records(batches)
        self.assertEqual(rows[0]["confirmation_status"], "confirmed")
        self.assertEqual(rows[0]["title"], "First")
        self.assertEqual(rows[0]["pages"], "1-9", "a filled field is never overwritten")

    def test_non_doi_entries_stay_distinct_but_cross_source_duplicates_collapse(self):
        batches = [
            {"source_name": "a.pdf", "records": [
                {"title": "Same", "raw_citation": "Same A 2020",
                 "confirmation_status": "review"},
                {"title": "Other", "raw_citation": "Other B 2021",
                 "confirmation_status": "review"},
            ]},
            {"source_name": "b.pdf", "records": [
                {"title": "Same", "raw_citation": "Same A 2020",
                 "confirmation_status": "not_found"},
                {"title": "Same", "raw_citation": "Same A 2020",
                 "confirmation_status": "review"},
            ]},
        ]
        rows, _warnings = merge_discovery_records(batches)
        self.assertEqual(len(rows), 3, "same-file twins stay separate rows")
        self.assertEqual([row["row_id"] for row in rows], ["r0001", "r0002", "r0003"])
        collapsed = [row for row in rows if row["title"] == "Same"][0]
        self.assertEqual(collapsed["sources"], ["a.pdf", "b.pdf"])
        self.assertEqual(collapsed["confirmation_status"], "review")

    def test_candidates_and_script_notes_are_carried_for_review_rows(self):
        candidates = [
            {"doi": "10.1/%d" % index, "title": "c%d" % index, "score": 0.5,
             "type_ok": True, "corporate_authors": ["ACME"], "junk": {"deep": 1}}
            for index in range(7)
        ]
        batches = [{
            "source_name": "a.pdf",
            "records": [{"title": "Needs review", "raw_citation": "raw",
                         "confirmation_status": "review"}],
            "candidates_list": [candidates],
            "script_notes": ["作者缺失，需人工核对"],
        }]
        rows, _warnings = merge_discovery_records(batches)
        row = rows[0]
        self.assertEqual(len(row["candidates"]), 5, "top 5 only")
        self.assertEqual(row["candidates"][0]["doi"], "10.1/0")
        self.assertNotIn("junk", row["candidates"][0])
        self.assertNotIn("corporate_authors", row["candidates"][0])
        self.assertEqual(row["script_note"], "作者缺失，需人工核对")

    def test_every_row_round_trips_through_bib_record(self):
        batches = [{"source_name": "a.pdf", "records": [
            confirmed("10.1/round", "Round trip"),
            {"title": "Loose", "raw_citation": "Loose raw", "confirmation_status": "review",
             "tier": "B?"},
        ]}]
        rows, warnings = merge_discovery_records(batches)
        self.assertEqual(warnings, [])
        for row in rows:
            parsed = BibRecord.from_dict(row)
            self.assertEqual(parsed.to_dict()["doi"], row["doi"])
            self.assertIn("row_id", row)
            self.assertNotIn("row_id", parsed.to_dict())

    def test_empty_input_is_an_empty_table(self):
        self.assertEqual(merge_discovery_records([]), ([], []))


# --------------------------------------------------------------------------- #
# Part 4 — run_discovery_batch
# --------------------------------------------------------------------------- #


class RunDiscoveryBatchTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.paths = init_portable_root(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def _fake(self, *, fail=(), cancel_at=None, on_call=None):
        """A stand-in for ``run_discovery`` that never touches the network."""
        calls: list = []

        def fake(path, *, paths, config, use_grobid, use_llm, offline, proxy_url,
                 on_progress, cancel_event, wait_if_paused, collect_candidates):
            name = Path(path).name
            calls.append({"name": name, "use_llm": use_llm, "use_grobid": use_grobid,
                          "offline": offline, "collect_candidates": collect_candidates})
            if on_call is not None:
                on_call(name, wait_if_paused)
            on_progress({"phase": "resolve", "done": 1, "total": 2, "current_item": name})
            on_progress({"phase": "resolve", "done": 2, "total": 2, "current_item": name})
            if name in fail:
                raise RuntimeError("cannot read %s" % name)
            return DiscoveryResult(
                input_kind="pdf", source_path=str(path),
                records=[record(doi="10.1/%s" % name, title=name,
                                confirmation_status="confirmed", decided_by="direct_doi",
                                tier="DIRECT")],
                confirmed=[], review=[], not_found=[], tier_counts={}, pdf_tiers={},
                grobid_used=True, llm_summary={}, warnings=["warn-%s" % name],
                cancelled=(cancel_at == name),
                candidates_list=[[]], script_notes=["note-%s" % name])

        return fake, calls

    def test_multiple_files_are_merged_with_dual_level_progress(self):
        fake, calls = self._fake()
        events: list = []
        payload = run_discovery_batch(
            [(self.root / "a.pdf", "a.pdf"), (self.root / "b.pdf", "b.pdf")],
            paths=self.paths, discover_fn=fake, on_progress=events.append)

        self.assertEqual(payload["input_kind"], "batch")
        self.assertEqual(payload["file_count"], 2)
        self.assertEqual(payload["completed_files"], 2)
        self.assertEqual(payload["failed_files"], [])
        self.assertEqual(payload["sources"], ["a.pdf", "b.pdf"])
        self.assertEqual(payload["counts"],
                         {"total": 2, "confirmed": 2, "review": 0, "not_found": 0})
        self.assertEqual([row["row_id"] for row in payload["records"]], ["r0001", "r0002"])
        self.assertFalse(payload["cancelled"])
        self.assertTrue(payload["grobid_used"])
        self.assertEqual([call["use_llm"] for call in calls], [False, False],
                         "batch discovery must never spawn a legacy LLM subprocess")
        self.assertTrue(all(call["collect_candidates"] for call in calls))

        phases = [event["meta"]["file_phase"] for event in events]
        self.assertEqual(phases, ["extract", "resolve", "resolve", "done",
                                  "extract", "resolve", "resolve", "done"])
        first = events[1]["meta"]
        self.assertEqual(first["file_index"], 1)
        self.assertEqual(first["file_total"], 2)
        self.assertEqual(first["file_name"], "a.pdf")
        self.assertEqual(first["ref_done"], 1)
        self.assertEqual(first["ref_total"], 2)
        self.assertIn("confirmed", first)
        self.assertIn("review", first)
        self.assertIn("not_found", first)

    def test_a_failing_file_is_recorded_and_the_batch_continues(self):
        fake, _calls = self._fake(fail={"bad.pdf"})
        payload = run_discovery_batch(
            [(self.root / "a.pdf", "a.pdf"), (self.root / "bad.pdf", "bad.pdf"),
             (self.root / "c.pdf", "c.pdf")],
            paths=self.paths, discover_fn=fake)

        self.assertEqual(payload["completed_files"], 2)
        self.assertEqual(len(payload["failed_files"]), 1)
        self.assertEqual(payload["failed_files"][0]["name"], "bad.pdf")
        self.assertIn("bad.pdf", payload["failed_files"][0]["error"])
        self.assertTrue(any(w.startswith("bad.pdf") for w in payload["warnings"]))
        self.assertEqual([row["doi"] for row in payload["records"]],
                         ["10.1/a.pdf", "10.1/c.pdf"])
        self.assertFalse(payload["cancelled"])

    def test_pause_inside_a_file_blocks_until_resumed(self):
        gate = threading.Event()
        gate.set()
        blocked = threading.Event()

        def on_call(name, wait_if_paused):
            if name != "a.pdf":
                return
            # 暂停发生在**第一份**文件处理期间：批量循环在启动第二份之前必须
            # 停在检查点上，而不是先跑起来再阻塞。
            gate.clear()

            def release_marker():
                time.sleep(0.1)
                blocked.set()

            threading.Thread(target=release_marker, daemon=True).start()

        def wait_if_paused():
            if not gate.is_set():
                blocked.wait(5.0)
                gate.wait(5.0)
            return True

        fake, calls = self._fake(on_call=on_call)
        result: dict = {}

        def run():
            result.update(run_discovery_batch(
                [(self.root / "a.pdf", "a.pdf"), (self.root / "b.pdf", "b.pdf")],
                paths=self.paths, discover_fn=fake, wait_if_paused=wait_if_paused))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(blocked.wait(3.0), "the batch must reach the checkpoint")
        time.sleep(0.1)
        self.assertEqual(len(calls), 1, "a paused batch must not start the next file")
        gate.set()
        thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(calls), 2)
        self.assertEqual(result["completed_files"], 2)

    def test_cancel_stops_between_files_and_keeps_partial_rows(self):
        cancel = threading.Event()

        def on_call(name, wait_if_paused):
            if name == "b.pdf":
                cancel.set()

        fake, calls = self._fake(on_call=on_call)
        payload = run_discovery_batch(
            [(self.root / "a.pdf", "a.pdf"), (self.root / "b.pdf", "b.pdf"),
             (self.root / "c.pdf", "c.pdf")],
            paths=self.paths, discover_fn=fake, cancel_event=cancel)

        self.assertTrue(payload["cancelled"])
        self.assertEqual([call["name"] for call in calls], ["a.pdf", "b.pdf"])
        self.assertEqual([row["doi"] for row in payload["records"]],
                         ["10.1/a.pdf", "10.1/b.pdf"],
                         "a file that finished after the cancel still counts")
        self.assertEqual(payload["completed_files"], 2)

    def test_a_file_reporting_cancelled_ends_the_batch(self):
        fake, calls = self._fake(cancel_at="a.pdf")
        payload = run_discovery_batch(
            [(self.root / "a.pdf", "a.pdf"), (self.root / "b.pdf", "b.pdf")],
            paths=self.paths, discover_fn=fake)
        self.assertTrue(payload["cancelled"])
        self.assertEqual([call["name"] for call in calls], ["a.pdf"])
        self.assertEqual(payload["file_count"], 2)
        self.assertEqual(payload["completed_files"], 1)

    def test_real_offline_run_over_two_doi_texts(self):
        first = self.root / "refs-a.txt"
        first.write_text("10.5555/alpha\n", encoding="utf-8")
        second = self.root / "refs-b.txt"
        second.write_text("10.5555/beta\n10.5555/alpha\n", encoding="utf-8")
        payload = run_discovery_batch(
            [(first, "refs-a.txt"), (second, "refs-b.txt")],
            paths=self.paths, offline=True)
        self.assertEqual(payload["file_count"], 2)
        self.assertEqual([row["doi"] for row in payload["records"]],
                         ["10.5555/alpha", "10.5555/beta"])
        shared = payload["records"][0]
        self.assertEqual(shared["sources"], ["refs-a.txt", "refs-b.txt"])
        self.assertEqual(shared["source_count"], 2)


# --------------------------------------------------------------------------- #
# Part 5 — /api/discover/start（HTTP 全链路）
# --------------------------------------------------------------------------- #


class DiscoverStartApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        web = base / "web"
        web.mkdir()
        (web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.handle = await start_server(self.root, web)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()
        self.runner: TaskRunner = self.handle.app[TASKS]  # type: ignore[index]

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    def headers(self) -> dict:
        return {TOKEN_HEADER: self.token}

    def staging(self) -> list:
        directory = self.paths.temp / "ui_discover"
        return list(directory.glob("*")) if directory.exists() else []

    async def start(self, payload) -> dict:
        async with self.session.post(self.base + "/api/discover/start", json=payload,
                                     headers=self.headers()) as response:
            body = await response.json()
            self.assertEqual(response.status, 202, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["task"]["kind"], "discover")
        self.assertTrue(body["task"]["pausable"])
        return body

    async def start_upload(self, form: FormData) -> dict:
        async with self.session.post(self.base + "/api/discover/start", data=form,
                                     headers=self.headers()) as response:
            body = await response.json()
            self.assertEqual(response.status, 202, body)
        return body

    async def await_task(self, task_id: str, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = self.runner.snapshot(task_id)
            if task is not None and task["state"] in TERMINAL:
                return task
            await asyncio.sleep(0.02)
        self.fail("task %s did not settle" % task_id)

    async def test_multipart_batch_merges_files_and_cleans_up(self):
        form = FormData()
        form.add_field("file", b"10.7777/alpha\n", filename="one.txt",
                       content_type="text/plain")
        form.add_field("file", b"10.7777/alpha\n10.7777/beta\n", filename="two.txt",
                       content_type="text/plain")
        form.add_field("offline", "1")
        body = await self.start_upload(form)

        task = await self.await_task(body["task_id"])
        self.assertEqual(task["state"], "done", task.get("message"))
        result = task["result"]
        self.assertEqual(result["file_count"], 2)
        self.assertEqual(result["completed_files"], 2)
        self.assertEqual([row["doi"] for row in result["records"]],
                         ["10.7777/alpha", "10.7777/beta"])
        alpha = result["records"][0]
        self.assertEqual(alpha["sources"], ["one.txt", "two.txt"])
        self.assertEqual(alpha["source_count"], 2)
        self.assertEqual(self.staging(), [], "staged uploads must be deleted")
        self.assertFalse((self.root / "data" / ".litman.lock").exists(),
                         "discovery must never take the DB lock")

    async def test_json_path_list_runs_each_file(self):
        first = Path(self._tmp.name) / "a.txt"
        first.write_text("10.8888/one\n", encoding="utf-8")
        second = Path(self._tmp.name) / "b.txt"
        second.write_text("10.8888/two\n", encoding="utf-8")
        body = await self.start({"file_paths": [str(first), str(second)], "offline": True})

        task = await self.await_task(body["task_id"])
        self.assertEqual(task["state"], "done", task.get("message"))
        self.assertEqual([row["doi"] for row in task["result"]["records"]],
                         ["10.8888/one", "10.8888/two"])
        self.assertTrue(first.is_file(), "a user path is read, never moved")
        self.assertEqual(self.staging(), [])

    async def test_newline_separated_file_path_is_accepted(self):
        first = Path(self._tmp.name) / "n1.txt"
        first.write_text("10.9999/one\n", encoding="utf-8")
        second = Path(self._tmp.name) / "n2.txt"
        second.write_text("10.9999/two\n", encoding="utf-8")
        body = await self.start({"file_path": "%s\n%s" % (first, second), "offline": True})
        task = await self.await_task(body["task_id"])
        self.assertEqual(task["state"], "done", task.get("message"))
        self.assertEqual(task["result"]["file_count"], 2)

    async def test_folder_scan_respects_recursive_flag(self):
        folder = Path(self._tmp.name) / "papers"
        (folder / "nested").mkdir(parents=True)
        (folder / "top.txt").write_text("10.6666/top\n", encoding="utf-8")
        (folder / "nested" / "deep.txt").write_text("10.6666/deep\n", encoding="utf-8")

        flat = await self.start({"folder_path": str(folder), "offline": True})
        task = await self.await_task(flat["task_id"])
        self.assertEqual(task["result"]["file_count"], 1)

        deep = await self.start({"folder_path": str(folder), "recursive": True,
                                 "offline": True})
        task = await self.await_task(deep["task_id"])
        self.assertEqual(task["result"]["file_count"], 2)
        # 相对路径排序：``nested/deep.txt`` 在 ``top.txt`` 之前。
        self.assertEqual([row["doi"] for row in task["result"]["records"]],
                         ["10.6666/deep", "10.6666/top"])

    async def test_empty_folder_and_missing_path_are_400(self):
        empty = Path(self._tmp.name) / "empty"
        empty.mkdir()
        async with self.session.post(self.base + "/api/discover/start",
                                     json={"folder_path": str(empty)},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "E_BATCH_EMPTY")

        async with self.session.post(self.base + "/api/discover/start",
                                     json={"file_path": str(empty / "nope.txt")},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 400)
            self.assertEqual((await response.json())["error"], "E_DISCOVER_PATH")

    async def test_too_many_uploaded_files_are_rejected(self):
        """超限拒收的语义没变，但测试用一个小上限，不再真传 ``MAX_BATCH_FILES+1``。

        Wave 33A 把上限提到 2000 之后，"真传 2001 份"会在磁盘上写 2000 个临时文件
        只为触发一次 400——那不是这条用例要证明的事（它要证明的是"第 N+1 份被拒、
        且一份都不留在暂存目录"）。所以把上限临时压到 3，语义逐字保留。
        """
        form = FormData()
        for index in range(4):
            form.add_field("file", b"10.1/x\n", filename="f%d.txt" % index,
                           content_type="text/plain")
        with mock.patch("litman.pipeline.orchestrator.MAX_BATCH_FILES", 3):
            async with self.session.post(self.base + "/api/discover/start", data=form,
                                         headers=self.headers()) as response:
                body = await response.json()
                self.assertEqual(response.status, 400)
                self.assertEqual(body["error"], "E_BATCH_TOO_MANY")
                self.assertIn("一次最多解析 3 个文件", body["detail"])
        self.assertEqual(self.staging(), [], "a rejected batch leaves nothing behind")

    async def test_text_payload_is_staged_then_removed(self):
        body = await self.start({"text": "10.4444/alpha\n", "offline": True})
        task = await self.await_task(body["task_id"])
        self.assertEqual(task["state"], "done", task.get("message"))
        self.assertEqual(task["result"]["source_name"], "粘贴文本")
        self.assertEqual(self.staging(), [])

    async def test_pause_resume_and_cancel_over_http(self):
        """A slow stand-in keeps the task alive so the endpoints can be exercised."""
        release = threading.Event()
        entered = threading.Event()

        def fake_batch(inputs, **kwargs):
            wait_if_paused = kwargs["wait_if_paused"]
            on_progress = kwargs.get("on_progress")
            for index in range(200):
                if not wait_if_paused():
                    return {"ok": True, "input_kind": "batch", "source_name": "",
                            "records": [], "counts": {"total": 0, "confirmed": 0,
                                                      "review": 0, "not_found": 0},
                            "tier_counts": {}, "grobid_used": False, "llm_summary": {},
                            "warnings": [], "sources": ["fake.txt"], "file_count": 1,
                            "completed_files": 0, "failed_files": [], "cancelled": True}
                entered.set()
                if on_progress is not None:
                    on_progress({"phase": "resolve", "done": index + 1, "total": 200,
                                 "current_item": "ref %d" % index,
                                 "meta": {"file_index": 1, "file_total": 1,
                                          "file_name": "fake.txt", "file_phase": "resolve",
                                          "ref_done": index + 1, "ref_total": 200,
                                          "confirmed": 0, "review": index + 1,
                                          "not_found": 0}})
                time.sleep(0.02)
            release.wait(1.0)
            return {"ok": True, "input_kind": "batch", "source_name": "",
                    "records": [], "counts": {"total": 0, "confirmed": 0, "review": 0,
                                              "not_found": 0},
                    "tier_counts": {}, "grobid_used": False, "llm_summary": {},
                    "warnings": [], "sources": ["fake.txt"], "file_count": 1,
                    "completed_files": 1, "failed_files": [], "cancelled": False}

        text = Path(self._tmp.name) / "fake.txt"
        text.write_text("10.1/x\n", encoding="utf-8")
        with mock.patch("litman.pipeline.orchestrator.run_discovery_batch", fake_batch):
            body = await self.start({"file_paths": [str(text)], "offline": True})
            task_id = body["task_id"]
            for _ in range(200):
                if entered.is_set():
                    break
                await asyncio.sleep(0.02)
            self.assertTrue(entered.is_set(), "the worker must start ticking")

            async with self.session.post(self.base + "/api/tasks/%s/pause" % task_id,
                                         headers=self.headers()) as response:
                payload = await response.json()
                self.assertEqual(response.status, 202, payload)
                self.assertTrue(payload["paused"])
                self.assertEqual(payload["task"]["state"], "paused")
                self.assertTrue(payload["task"]["paused"])
                self.assertIn("file_index", payload["task"]["meta"])

            async with self.session.post(self.base + "/api/tasks/%s/pause" % task_id,
                                         headers=self.headers()) as response:
                payload = await response.json()
                self.assertEqual(response.status, 200, "already paused is a no-op")
                self.assertTrue(payload["paused"])

            async with self.session.post(self.base + "/api/tasks/%s/resume" % task_id,
                                         headers=self.headers()) as response:
                payload = await response.json()
                self.assertEqual(response.status, 202, payload)
                self.assertTrue(payload["resumed"])
                self.assertEqual(payload["task"]["state"], "running")

            frozen = self.runner.snapshot(task_id)["done"]
            async with self.session.post(self.base + "/api/tasks/%s/pause" % task_id,
                                         headers=self.headers()) as response:
                self.assertEqual(response.status, 202)
            await asyncio.sleep(0.05)
            paused_done = self.runner.snapshot(task_id)["done"]
            await asyncio.sleep(0.2)
            self.assertEqual(self.runner.snapshot(task_id)["done"], paused_done,
                             "a paused task stops reporting progress")
            self.assertGreaterEqual(paused_done, frozen)

            async with self.session.post(self.base + "/api/tasks/%s/cancel" % task_id,
                                         headers=self.headers()) as response:
                self.assertEqual(response.status, 202)
            task = await self.await_task(task_id, timeout=5.0)
            self.assertEqual(task["state"], "cancelled")
            self.assertTrue(task["cancelled"])
            release.set()

    async def test_pause_on_a_non_pausable_task_is_409(self):
        gate = threading.Event()

        def worker(emit, cancel):
            gate.wait(5.0)
            return {}

        snapshot = self.runner.start("legacy", worker)
        try:
            async with self.session.post(
                    self.base + "/api/tasks/%s/pause" % snapshot["task_id"],
                    headers=self.headers()) as response:
                body = await response.json()
                self.assertEqual(response.status, 409)
                self.assertEqual(body["error"], "E_TASK_NOT_PAUSABLE")
        finally:
            gate.set()
            wait_terminal(self.runner, snapshot["task_id"])

    async def test_unknown_task_is_404_for_both_endpoints(self):
        for action in ("pause", "resume"):
            async with self.session.post(self.base + "/api/tasks/missing/%s" % action,
                                         headers=self.headers()) as response:
                self.assertEqual(response.status, 404)
                self.assertEqual((await response.json())["error"], "E_TASK_MISSING")

    async def test_legacy_discover_endpoint_still_answers(self):
        async with self.session.post(self.base + "/api/discover",
                                     json={"text": "10.3333/legacy", "offline": True},
                                     headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["counts"]["total"], 1)
        self.assertNotIn("sources", body, "the legacy payload keeps its shape")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
