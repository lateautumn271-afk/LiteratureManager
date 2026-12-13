"""V4.0 Wave 33A：持久化发现会话 + 批量上限 2000 + 零 413 服务端交接。

这一波只改后端，但改的是"一次能不能吃下 2000 份 PDF"这条主干，所以验收分成
八块，每块守一条会被人真实踩到的边界：

1. **上限与文案**：``MAX_BATCH_FILES`` 是 2000，超限仍是 ``E_BATCH_TOO_MANY``
   但 detail 是人话；60 份文件（旧上限 50 会拒）能跑通。
2. **``DiscoverySessionStore`` 的合并语义**：逐文件落盘、跨文件按 DOI 折叠、
   同一文件里的同文无 DOI 引文不折叠、状态与档位高者为准、只补空位。
3. **行号永不漂移**：续跑只跑剩下的 ``pending``，合并后已有 ``row_id`` 原样不动
   —— 前端选中的 ``r0003`` 必须还是同一篇文献。
4. **服务端读写**：``latest`` / ``rows``（筛选+搜索+分页）/ ``PATCH`` 人工改行 /
   ``export-dois``。
5. **裁决闭环**：``prepare`` 只带 session_id（请求体 < 1 KB）、``apply`` 写回库里
   并推进游标（再 prepare 不会重发已裁决行）。
6. **零 413**：``/api/pipeline/start`` 走 session_id + 三种 selection；旧 records
   模式与 2 MiB 请求体都不再撞 HTTP 层限制。
7. **物理隔离**：主库 ``data/litman.sqlite3`` 持有排他锁时，会话库照常读写。
8. **结果不进内存**：超过 ``INLINE_RECORDS_LIMIT`` 的任务结果自动截断并报总数。

全程离线：发现一律 ``offline=True`` 或纯 DOI 文本，裁决使用 ``enrich_abstracts:
false`` 且候选已在白名单里（``decide`` 分支不过网），Stage-2 用注入的假执行器。
"""

from __future__ import annotations

import asyncio
import gc
import io
import json
import sys
import tempfile
import time
import unittest
import warnings as warnings_module
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp import ClientSession, FormData  # noqa: E402

from litman.db import Database  # noqa: E402
from litman.discovery.bib_record import BibRecord  # noqa: E402
from litman.pipeline.discovery_store import (  # noqa: E402
    DEFAULT_QUERY_LIMIT,
    DISCOVERY_DB_FILENAME,
    MAX_QUERY_LIMIT,
    MAX_RETAINED_SESSIONS,
    DiscoverySessionError,
    DiscoverySessionStore,
)
from litman.pipeline.orchestrator import (  # noqa: E402
    INLINE_RECORDS_LIMIT,
    MAX_BATCH_FILES,
    PipelineResult,
    batch_too_many_message,
    collect_batch_files,
    run_discovery_batch,
)
from litman.portable import PortableError, init_portable_root  # noqa: E402
from litman.server import db_access  # noqa: E402
from litman.server.app import MAX_REQUEST_BODY_BYTES, start_server  # noqa: E402
from litman.server.pipeline_manager import PipelineManager  # noqa: E402
from litman.server.task_runner import TASKS, TERMINAL  # noqa: E402

TOKEN_HEADER = "X-Litman-Token"


def confirmed(doi: str, title: str = "", **extra) -> dict:
    payload = {"doi": doi, "title": title or doi, "confirmation_status": "confirmed",
               "decided_by": "direct_doi", "source": "direct_doi", "tier": "DIRECT"}
    payload.update(extra)
    return payload


def review(title: str, raw: str, **extra) -> dict:
    payload = {"title": title, "raw_citation": raw, "confirmation_status": "review"}
    payload.update(extra)
    return payload


def record(**fields) -> BibRecord:
    fields.setdefault("confirmation_status", "review")
    return BibRecord(**fields)


class FakeExecutor:
    """假的 Stage-2：只建一个 job、更新状态，不碰网络也不碰文件。"""

    def __init__(self, *, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls: list = []

    def __call__(self, db, paths, config, library_id, records, **kwargs):
        job_id = db.create_job(library_id, "pipeline")
        self.calls.append({"library_id": library_id, "records": list(records),
                           "job_id": job_id})
        counts = {"total": 0, "archived_new": 0, "failed": 0, "remaining": 0}
        items = []
        should_stop = kwargs.get("should_stop")
        for index, item in enumerate(records):
            if should_stop is not None and should_stop():
                counts["remaining"] = len(records) - index
                break
            if self.delay:
                time.sleep(self.delay)
            counts["total"] += 1
            counts["archived_new"] += 1
            items.append({"doi": item.doi, "title": item.title, "status": "archived_new"})
        paused = counts["remaining"] > 0
        stage = "PAUSED" if paused else "COMPLETED"
        db.update_job_state(job_id, "PAUSED" if paused else "DONE", stage=stage)
        return PipelineResult(ok=True, mode="two-stage", stage=stage,
                              library_id=library_id, job_id=job_id,
                              counts=counts, items=items)


# --------------------------------------------------------------------------- #
# 1. 上限与文案
# --------------------------------------------------------------------------- #


class BatchCapTests(unittest.TestCase):
    def test_the_cap_is_two_thousand_and_the_inline_floor_is_five_hundred(self):
        self.assertEqual(MAX_BATCH_FILES, 2000)
        self.assertEqual(INLINE_RECORDS_LIMIT, 500)
        self.assertEqual(MAX_REQUEST_BODY_BYTES, 64 * 1024 * 1024)

    def test_the_over_the_limit_message_names_both_numbers_in_plain_chinese(self):
        message = batch_too_many_message(2001, 2000)
        self.assertIn("2000", message)
        self.assertIn("2001", message)
        self.assertIn("一次最多解析", message)
        self.assertIn("分批", message, "提示必须给出下一步怎么做")
        # 错误码是前端的分支依据，措辞改了它不能动。
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for index in range(4):
                (folder / ("x%d.txt" % index)).write_text("x", encoding="utf-8")
            with self.assertRaises(PortableError) as caught:
                collect_batch_files(folder, max_files=3)
            self.assertEqual(caught.exception.code, "E_BATCH_TOO_MANY")
            self.assertIn("一次最多解析 3 个文件（当前 4 个）", caught.exception.detail)

    def test_sixty_files_are_no_longer_over_the_limit(self):
        """旧上限 50 会在这里报 E_BATCH_TOO_MANY；2000 之后它只是普通一批。"""
        self.assertGreater(60, 50)
        self.assertLess(60, MAX_BATCH_FILES)


# --------------------------------------------------------------------------- #
# 2/3. DiscoverySessionStore：落盘、合并、行号
# --------------------------------------------------------------------------- #


class DiscoverySessionStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "root"
        self.root.mkdir()
        self.store = DiscoverySessionStore(self.root)
        self.files = []
        for index, text in enumerate(("10.9000/one\n", "10.9000/two\n", "10.9000/three\n")):
            path = Path(self._tmp.name) / ("f%d.txt" % index)
            path.write_text(text, encoding="utf-8")
            self.files.append((path, path.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def session(self, entries=None, **kwargs) -> str:
        return self.store.create_session(entries if entries is not None else self.files,
                                         **kwargs)

    def test_the_database_lives_in_its_own_directory_next_to_the_staging_files(self):
        session_id = self.session()
        self.assertTrue(self.store.path.is_file())
        self.assertEqual(self.store.path.name, DISCOVERY_DB_FILENAME)
        self.assertEqual(self.store.directory.name, "staging_discovery")
        self.assertFalse((self.root / "data" / DISCOVERY_DB_FILENAME).exists(),
                         "会话库绝不能是主库")
        detail = self.store.get_session(session_id)
        self.assertEqual(detail["status"], "running")
        self.assertEqual(detail["total_files"], 3)
        self.assertEqual(detail["pending_files"], 3)
        self.assertTrue(detail["resumable"])
        self.assertEqual([item["status"] for item in self.store.get_pending_files(session_id)],
                         ["pending"] * 3)

    def test_each_file_lands_immediately_and_the_counts_follow(self):
        session_id = self.session()
        first = self.store.record_file_result(
            session_id, 1, display_name="f0.txt",
            records=[record(doi="10.9000/one"), record(doi="10.9000/two")])
        self.assertEqual(first["counts"]["total"], 2)
        self.assertEqual(first["completed_files"], 1)
        self.assertEqual(first["pending_files"], 2)
        self.assertEqual(first["status"], "running")

        # 此刻库里就有这两行——"跑到一半崩了"不再是零。
        rows = self.store.all_rows(session_id)
        self.assertEqual([row["doi"] for row in rows], ["10.9000/one", "10.9000/two"])

        second = self.store.record_file_result(
            session_id, 2, display_name="f1.txt", records=[record(doi="10.9000/three")])
        self.assertEqual(second["counts"]["total"], 3)
        self.assertEqual(second["completed_files"], 2)

    def test_doi_folding_follows_the_orchestrator_rules(self):
        session_id = self.session()
        self.store.record_file_result(
            session_id, 1, display_name="a.pdf", records=[
                record(doi="10.1234/Mixed", title="", tier="A", decided_by="auto",
                       confirmation_status="review", year=2020)])
        self.store.record_file_result(
            session_id, 2, display_name="b.pdf", records=[
                record(doi="https://doi.org/10.1234/mixed", title="Real title",
                       confirmation_status="confirmed", tier="DIRECT",
                       decided_by="direct_doi", journal="Nature")])
        rows = self.store.all_rows(session_id)
        self.assertEqual(len(rows), 1, "同一个 DOI 在两份文件里必须折成一行")
        row = rows[0]
        self.assertEqual(row["doi"], "10.1234/mixed")
        self.assertEqual(row["confirmation_status"], "confirmed", "状态高者为准")
        self.assertEqual(row["tier"], "DIRECT", "档位高者为准")
        self.assertEqual(row["title"], "Real title", "空字段从另一份补齐")
        self.assertEqual(row["year"], 2020, "空字段从较弱的副本补齐")
        self.assertEqual(row["sources"], ["a.pdf", "b.pdf"])
        self.assertEqual(row["source_count"], 2)

    def test_same_file_twins_stay_separate_but_cross_file_duplicates_collapse(self):
        session_id = self.session()
        self.store.record_file_result(
            session_id, 1, display_name="p.pdf",
            records=[record(title="Same", raw_citation="Same A 2020")])
        self.store.record_file_result(
            session_id, 2, display_name="q.pdf",
            records=[record(title="Same", raw_citation="Same A 2020"),
                     record(title="Same", raw_citation="Same A 2020")])
        rows = self.store.all_rows(session_id)
        self.assertEqual(len(rows), 2, "同一文件里的两条同文引文是两条独立条目")
        self.assertEqual(rows[0]["sources"], ["p.pdf", "q.pdf"], "跨文件同文才折叠")
        self.assertEqual(rows[1]["sources"], ["q.pdf"])

    def test_row_ids_never_drift_when_a_second_wave_is_merged(self):
        session_id = self.session()
        self.store.record_file_result(
            session_id, 1, display_name="f0.txt",
            records=[record(doi="10.9000/one")])
        before = [(row["row_id"], row["doi"]) for row in self.store.all_rows(session_id)]
        self.assertEqual(before, [("r0001", "10.9000/one")])

        self.store.record_file_result(
            session_id, 3, display_name="f2.txt",
            records=[record(doi="10.9000/three"), record(doi="10.9000/one")])
        after = [(row["row_id"], row["doi"]) for row in self.store.all_rows(session_id)]
        self.assertEqual(after[0], ("r0001", "10.9000/one"),
                         "已被引用的 row_id 必须原地不动")
        self.assertEqual([item[0] for item in after], ["r0001", "r0002"])
        self.assertEqual(after[1][1], "10.9000/three")

    def test_row_ids_past_ten_thousand_just_keep_growing(self):
        session_id = self.session([])
        records = [record(doi="10.9100/%d" % index) for index in range(10_002)]
        self.store.record_file_result(session_id, 1, display_name="big.txt",
                                      records=records)
        rows = self.store.all_rows(session_id)
        self.assertEqual(len(rows), 10_002)
        self.assertEqual(rows[0]["row_id"], "r0001")
        self.assertEqual(rows[9999]["row_id"], "r10000")
        self.assertEqual(rows[-1]["row_id"], "r10002")

    def test_a_failed_file_is_recorded_with_its_error_and_a_warning(self):
        session_id = self.session()
        self.store.record_file_error(session_id, 2, display_name="broken.pdf",
                                     error_detail="RuntimeError: 损坏",
                                     warning_text="broken.pdf: 文件头损坏")
        files = self.store.get_pending_files(session_id, include_failed=True)
        # include_failed 是"连失败的一起交出来"，所以剩下两份 pending 也在里面。
        self.assertEqual([item["status"] for item in files],
                         ["pending", "failed", "pending"])
        self.assertEqual(files[1]["file_index"], 2)
        self.assertEqual(files[1]["error"], "RuntimeError: 损坏")
        detail = self.store.get_session(session_id)
        self.assertEqual(detail["failed_files_count"], 1)
        self.assertEqual([item["display_name"] for item in detail["failed_files"]],
                         ["broken.pdf"])
        self.assertTrue(any("文件头损坏" in item for item in detail["warnings"]))
        # 默认不把失败文件塞回续跑：重跑会盖掉错误记录。
        self.assertEqual([item["file_index"] for item in
                          self.store.get_pending_files(session_id)], [1, 3])

    def test_finalize_reports_pending_files_and_marks_a_partial_run_paused(self):
        session_id = self.session()
        self.store.record_file_result(session_id, 1, display_name="f0.txt",
                                      records=[record(doi="10.9000/one")])
        summary = self.store.finalize_session(session_id)
        self.assertEqual(summary["status"], "paused", "还有没跑的文件就不是完成")
        self.assertEqual(summary["pending_files"], 2)
        self.assertEqual(summary["counts"]["total"], 1)

        self.store.record_file_result(session_id, 2, display_name="f1.txt",
                                      records=[record(doi="10.9000/two")])
        self.store.record_file_result(session_id, 3, display_name="f2.txt",
                                      records=[record(doi="10.9000/three")])
        done = self.store.finalize_session(session_id)
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["pending_files"], 0)
        self.assertEqual(done["completed_files"], 3)

    def test_sources_fall_back_to_the_file_names_when_nothing_was_found(self):
        session_id = self.session()
        self.store.record_file_result(session_id, 1, display_name="f0.txt", records=[])
        summary = self.store.finalize_session(session_id)
        self.assertEqual(summary["counts"]["total"], 0)
        self.assertIn("f0.txt", summary["sources"])

    def test_query_rows_filters_searches_and_paginates(self):
        session_id = self.session()
        self.store.record_file_result(
            session_id, 1, display_name="a.pdf", records=[
                confirmed("10.9200/one", "Deep learning for atoms",
                          authors=["Zhang, Wei"], year=2020),
                review("Needs review", "Needs review raw", candidates=[],
                       adjudication_verdict=""),
            ])
        self.store.record_file_result(
            session_id, 2, display_name="b.pdf", records=[
                confirmed("10.9200/two", "Protein folding", tier="A", decided_by="auto"),
            ])

        page = self.store.query_rows(session_id)
        self.assertEqual(page["total"], 3)
        self.assertEqual(page["limit"], DEFAULT_QUERY_LIMIT)
        self.assertEqual([row["row_id"] for row in page["rows"]],
                         ["r0001", "r0002", "r0003"])
        self.assertIn("row_seq", page["rows"][0])

        self.assertEqual(self.store.query_rows(session_id, status="confirmed")["total"], 2)
        self.assertEqual(self.store.query_rows(session_id, status="review")["total"], 1)
        self.assertEqual(self.store.query_rows(session_id, tier="A")["total"], 1)
        self.assertEqual(self.store.query_rows(session_id, only_with_doi=True)["total"], 2)
        self.assertEqual(self.store.query_rows(session_id, source="a.pdf")["total"], 2)
        self.assertEqual(self.store.query_rows(session_id, source="b.pdf")["total"], 1)
        # 搜索覆盖 doi / title / 原引文 / 作者
        self.assertEqual(self.store.query_rows(session_id, q="10.9200/two")["total"], 1)
        self.assertEqual(self.store.query_rows(session_id, q="PROTEIN")["total"], 1)
        self.assertEqual(self.store.query_rows(session_id, q="zhang")["total"], 1)
        self.assertEqual(self.store.query_rows(session_id, q="raw")["total"], 1)
        self.assertEqual(self.store.query_rows(session_id, q="nothing-here")["total"], 0)

        paged = self.store.query_rows(session_id, offset=1, limit=1)
        self.assertEqual(paged["total"], 3, "total 是筛选后的总数，不受分页影响")
        self.assertEqual([row["row_id"] for row in paged["rows"]], ["r0002"])
        self.assertEqual(paged["offset"], 1)
        self.assertLessEqual(self.store.query_rows(session_id, limit=10 ** 6)["limit"],
                             MAX_QUERY_LIMIT)

    def test_patch_a_row_persists_and_refreshes_the_counts(self):
        session_id = self.session()
        self.store.record_file_result(
            session_id, 1, display_name="a.pdf",
            records=[review("Loose title", "Loose raw")])
        updated = self.store.update_row(session_id, "r0001", {
            "doi": "10.9300/manual", "confirmation_status": "confirmed",
            "decided_by": "human", "tier": "B", "title": "Edited title",
        })
        self.assertEqual(updated["row"]["doi"], "10.9300/manual")
        self.assertEqual(updated["row"]["title"], "Edited title")
        self.assertEqual(updated["counts"],
                         {"total": 1, "confirmed": 1, "review": 0, "not_found": 0})
        self.assertEqual(updated["tier_counts"]["B"], 1)
        # 落盘了，不是只活在返回值里
        stored = self.store.get_row(session_id, "r0001")
        self.assertEqual(stored["confirmation_status"], "confirmed")
        self.assertEqual(stored["doi"], "10.9300/manual")

        self.assertIsNone(self.store.update_row(session_id, "r9999", {"title": "x"}))
        with self.assertRaises(ValueError):
            self.store.update_row(session_id, "r0001",
                                  {"confirmation_status": "maybe"})
        with self.assertRaises(ValueError):
            self.store.update_row(session_id, "r0001", {})

    def test_export_three_selection_modes_and_dedupe_dois(self):
        session_id = self.session()
        self.store.record_file_result(
            session_id, 1, display_name="a.pdf", records=[
                confirmed("10.9400/one"), confirmed("10.9400/two"),
                review("Pending", "Pending raw")])
        self.store.record_file_result(
            session_id, 2, display_name="b.pdf", records=[
                confirmed("10.9400/ONE")])  # 大小写不同 = 同一个 DOI

        everything = self.store.export_selected_records(session_id)
        self.assertEqual([item.doi for item in everything], ["10.9400/one", "10.9400/two"])
        self.assertTrue(all(item.is_confirmed and item.doi for item in everything))
        self.assertEqual(self.store.export_selected_records(
            session_id, {"mode": "all_confirmed"}), everything)

        included = self.store.export_selected_records(
            session_id, {"mode": "include_row_ids", "row_ids": ["r0003"]})
        self.assertEqual([item.doi for item in included], [None],
                         "显式点名时不过滤状态——校验交给调用方")
        excluded = self.store.export_selected_records(
            session_id, {"mode": "exclude_row_ids", "row_ids": ["r0001"]})
        self.assertEqual([item.doi for item in excluded], ["10.9400/two"])

        self.assertEqual(self.store.export_selected_dois(session_id),
                         ["10.9400/one", "10.9400/two"])
        self.assertEqual(self.store.export_selected_dois(
            session_id, {"mode": "include_row_ids", "row_ids": ["r0003", "r0001"]}),
            ["10.9400/one"], "点名里没有 DOI 的行直接跳过")
        for bad in ({"mode": "bogus"}, {"mode": "include_row_ids", "row_ids": []}, "x"):
            with self.assertRaises(ValueError):
                self.store.export_selected_records(session_id, bad)

    def test_adjudication_decisions_land_in_the_database_and_advance_the_cursor(self):
        session_id = self.session()
        self.store.record_file_result(
            session_id, 1, display_name="a.pdf",
            records=[review("Needs review", "Needs review raw")],
            candidates_list=[[{"doi": "10.9500/cand", "title": "Candidate"}]])
        pending, anchors, source_name = self.store.load_for_adjudication(session_id)
        self.assertEqual([item["row_id"] for item in pending], ["r0001"])
        self.assertEqual(anchors, [])
        self.assertIn(source_name, ("", "a.pdf"))

        applied = self.store.apply_adjudication_decisions(session_id, {"decisions": [
            {"row_id": "r0001", "verdict": "confirmed", "doi": "10.9500/CAND",
             "reason": "候选元数据一致", "recovered": False,
             "metadata": {"title": "Candidate title", "authors": ["Zhang, Wei"],
                          "year": 2021, "journal": "Nature", "volume": "3",
                          "pages": "1-9", "kind": "ARTICLE"}},
            {"row_id": "r9999", "verdict": "confirmed", "doi": "10.9500/ghost"},
        ]})
        self.assertEqual(applied["applied"], 1, "不存在的行不参与计数")
        self.assertEqual(applied["confirmed"], 1)
        self.assertEqual(applied["counts"]["confirmed"], 1)

        row = self.store.get_row(session_id, "r0001")
        self.assertEqual(row["doi"], "10.9500/cand")
        self.assertEqual(row["confirmation_status"], "confirmed")
        self.assertEqual(row["decided_by"], "llm")
        self.assertEqual(row["tier"], "B")
        self.assertEqual(row["adjudication_verdict"], "confirmed")
        self.assertEqual(row["title"], "Candidate title", "元数据非空即覆盖")
        self.assertEqual(row["authors"], ["Zhang, Wei"])

        # 游标：已裁决的行不会再进待裁决集合。
        pending_after, anchors_after, _ = self.store.load_for_adjudication(session_id)
        self.assertEqual(pending_after, [])
        self.assertEqual([item["row_id"] for item in anchors_after], ["r0001"])

    def test_rejected_and_blocked_rows_still_record_a_verdict(self):
        """只记理由不记 verdict，下一批会把它们重新算进待裁决——游标就卡死了。"""
        session_id = self.session()
        self.store.record_file_result(
            session_id, 1, display_name="a.pdf",
            records=[review("One", "One raw"), review("Two", "Two raw")])
        applied = self.store.apply_adjudication_decisions(session_id, [
            {"row_id": "r0001", "verdict": "rejected", "reason": "不是同一著作"},
            {"row_id": "r0002", "verdict": "blocked", "reason": "DOI 不在候选里"},
        ])
        self.assertEqual((applied["rejected"], applied["blocked"]), (1, 1))
        self.assertEqual(self.store.get_row(session_id, "r0001")["adjudication_verdict"],
                         "rejected")
        self.assertEqual(self.store.get_row(session_id, "r0002")["adjudication_verdict"],
                         "blocked")
        self.assertEqual(self.store.load_for_adjudication(session_id)[0], [])

    def test_only_the_latest_sessions_are_kept(self):
        for index in range(MAX_RETAINED_SESSIONS + 5):
            session_id = self.session([self.files[0]], resumable=True)
            self.store.finalize_session(session_id)
        fresh = self.session([self.files[0]])
        sessions = self.store.list_sessions(limit=200)
        self.assertLessEqual(len(sessions), MAX_RETAINED_SESSIONS + 1)
        self.assertEqual(sessions[0]["session_id"], fresh, "最新的排在最前")
        self.assertEqual(self.store.get_latest_session()["session_id"], fresh)
        self.assertIsNotNone(self.store.get_session(fresh), "正在跑的会话不会被清掉")

    def test_a_running_session_that_never_reported_back_is_eventually_pruned(self):
        """进程崩溃留下的 running 孤儿要能被清走，否则库只涨不消。"""
        session_id = self.session([self.files[0]])
        with self.store._connect() as conn:  # 只为了把 updated_at 拨到很久以前
            conn.execute("UPDATE discovery_sessions SET updated_at = ? WHERE session_id = ?",
                         ("2020-01-01T00:00:00Z", session_id))
        for _ in range(MAX_RETAINED_SESSIONS + 2):
            self.store.finalize_session(self.session([self.files[0]]))
        self.assertIsNone(self.store.get_session(session_id))

    def test_no_connection_is_left_open(self):
        with warnings_module.catch_warnings(record=True) as caught:
            warnings_module.simplefilter("always")
            store = DiscoverySessionStore(self.root)
            session_id = store.create_session(self.files)
            store.record_file_result(session_id, 1, display_name="f0.txt",
                                     records=[record(doi="10.9000/one")])
            store.query_rows(session_id, q="one")
            store.get_session(session_id)
            store.list_sessions()
            store.finalize_session(session_id)
            del store
            gc.collect()
        leaked = [item for item in caught
                  if issubclass(item.category, ResourceWarning)]
        self.assertEqual([str(item.message) for item in leaked], [],
                         "短连接必须在 finally 里关掉")

    def test_the_unknown_session_id_is_a_stable_error_code(self):
        with self.assertRaises(DiscoverySessionError) as caught:
            self.store.finalize_session("ds-nope")
        self.assertEqual(caught.exception.code, "E_SESSION_NOT_FOUND")
        self.assertIsNone(self.store.get_session("ds-nope"))
        self.assertIsNone(self.store.get_latest_session(), "还没有任何会话")
        with self.assertRaises(DiscoverySessionError):
            self.store.load_for_adjudication("ds-nope")


class SessionIsolationTests(unittest.TestCase):
    def test_the_session_db_works_while_the_main_database_is_locked(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            init_portable_root(root)
            store = DiscoverySessionStore(root)
            database = Database(root)  # 拿住 .litman.lock
            try:
                self.assertTrue(db_access.db_locked(root))
                with self.assertRaises(db_access.DatabaseError) as caught:
                    with db_access.short_db(root):
                        pass
                self.assertEqual(caught.exception.code, "E_DB_LOCKED")

                source = Path(tmp) / "a.txt"
                source.write_text("10.9600/one\n", encoding="utf-8")
                session_id = store.create_session([(source, "a.txt")])
                store.record_file_result(session_id, 1, display_name="a.txt",
                                         records=[record(doi="10.9600/one")])
                self.assertEqual(store.query_rows(session_id)["total"], 1)
                self.assertEqual(store.export_selected_dois(
                    session_id, {"mode": "include_row_ids", "row_ids": ["r0001"]}),
                    ["10.9600/one"])
                final = store.finalize_session(session_id)
                self.assertEqual(final["counts"]["total"], 1)
            finally:
                database.close()
            self.assertFalse(db_access.db_locked(root))


# --------------------------------------------------------------------------- #
# 2b. 批量发现本身：逐文件落盘 + 续跑
# --------------------------------------------------------------------------- #


class BatchRunWithSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        self.store = DiscoverySessionStore(self.root)
        self.files = []
        for index in range(3):
            path = Path(self._tmp.name) / ("r%d.txt" % index)
            path.write_text("10.9700/r%d\n" % index, encoding="utf-8")
            self.files.append((path, path.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_batch(self, entries, **kwargs):
        return run_discovery_batch(entries, paths=self.paths, offline=True,
                                   use_grobid=False, **kwargs)

    def test_without_a_store_the_payload_is_byte_for_byte_the_old_shape(self):
        payload = self.run_batch(self.files)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["file_count"], 3)
        self.assertEqual(payload["completed_files"], 3)
        self.assertEqual(len(payload["records"]), 3)
        for key in ("session_id", "pending_files", "resumable", "total_records"):
            self.assertNotIn(key, payload, "没有会话时一个多余字段都不该出现")

    def test_with_a_store_the_rows_come_from_the_database_and_carry_the_session_id(self):
        session_id = self.store.create_session(self.files, options={"offline": True})
        payload = self.run_batch(self.files, session_store=self.store,
                                 session_id=session_id)
        self.assertEqual(payload["session_id"], session_id)
        self.assertEqual(payload["session_status"], "completed")
        self.assertEqual(payload["pending_files"], 0)
        self.assertTrue(payload["resumable"])
        self.assertEqual(payload["total_records"], 3)
        self.assertEqual([row["row_id"] for row in payload["records"]],
                         ["r0001", "r0002", "r0003"])
        self.assertEqual(self.store.query_rows(session_id)["total"], 3)

    def test_progress_meta_carries_the_session_id(self):
        session_id = self.store.create_session(self.files, options={"offline": True})
        seen: list = []
        self.run_batch(self.files, session_store=self.store, session_id=session_id,
                       on_progress=seen.append)
        self.assertTrue(seen)
        self.assertTrue(all(item["meta"].get("session_id") == session_id
                            for item in seen))
        self.assertEqual([item["meta"]["file_index"] for item in seen][:1], [1])

    def test_resuming_only_runs_the_pending_files_and_keeps_the_row_ids(self):
        session_id = self.store.create_session(self.files, options={"offline": True})
        first = self.run_batch(self.files[:2], session_store=self.store,
                               session_id=session_id)
        self.assertEqual(first["session_status"], "paused")
        self.assertEqual(first["pending_files"], 1)
        before = [(row["row_id"], row["doi"]) for row in first["records"]]

        pending = self.store.get_pending_files(session_id)
        self.assertEqual([item["file_index"] for item in pending], [3])
        resume_entries = [(Path(item["path"]), item["display_name"]) for item in pending]
        metas = [{"file_index": item["file_index"], "display_name": item["display_name"]}
                 for item in pending]
        second = self.run_batch(resume_entries, session_store=self.store,
                                session_id=session_id, file_entries_meta=metas)
        self.assertEqual(second["session_status"], "completed")
        self.assertEqual(second["file_count"], 1, "只跑剩下的那一份")
        after = [(row["row_id"], row["doi"]) for row in second["records"]]
        self.assertEqual(after[:2], before, "续跑不能让已存在的 row_id 漂移")
        self.assertEqual(len(after), 3)
        self.assertEqual(after[2][0], "r0003")

    def test_a_broken_file_is_recorded_and_does_not_stop_the_batch(self):
        session_id = self.store.create_session(self.files, options={"offline": True})

        def flaky(path, **kwargs):
            if Path(path).name == "r1.txt":
                raise RuntimeError("解析器炸了")
            from litman.pipeline.orchestrator import run_discovery

            return run_discovery(path, **kwargs)

        payload = self.run_batch(self.files, session_store=self.store,
                                 session_id=session_id, discover_fn=flaky)
        self.assertEqual(payload["completed_files"], 2)
        self.assertEqual(len(payload["failed_files"]), 1)
        self.assertEqual([row["doi"] for row in payload["records"]],
                         ["10.9700/r0", "10.9700/r2"])
        detail = self.store.get_session(session_id)
        self.assertEqual(detail["failed_files_count"], 1)
        self.assertEqual(detail["status"], "completed")
        self.assertTrue(any("解析器炸了" in item for item in detail["warnings"]))


# --------------------------------------------------------------------------- #
# 4-6. HTTP：会话端点、裁决闭环、零 413
# --------------------------------------------------------------------------- #


class _ServerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        self.work = base / "docs"
        self.work.mkdir()
        self.library_dir = base / "lib-a"
        self.library_dir.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>",
                                            encoding="utf-8")
        self.executor = FakeExecutor()
        self.manager = PipelineManager(self.root, execute_fn=self.executor)
        self.handle = await start_server(self.root, self.web,
                                         pipeline_manager=self.manager)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()
        self.runner = self.handle.app[TASKS]

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self.manager.shutdown(timeout=5.0)
        self._tmp.cleanup()

    # -- helpers ------------------------------------------------------------

    def headers(self) -> dict:
        return {TOKEN_HEADER: self.token}

    def store(self) -> DiscoverySessionStore:
        return DiscoverySessionStore(self.root)

    def make_files(self, count: int, prefix: str = "p") -> list[str]:
        paths = []
        for index in range(count):
            path = self.work / ("%s%d.txt" % (prefix, index))
            path.write_text("10.8800/%s%d\n" % (prefix, index), encoding="utf-8")
            paths.append(str(path))
        return paths

    async def get(self, path: str):
        async with self.session.get(self.base + path, headers=self.headers()) as response:
            return response.status, await response.json()

    async def post(self, path: str, payload=None):
        async with self.session.post(self.base + path, json=payload or {},
                                     headers=self.headers()) as response:
            return response.status, await response.json()

    async def patch(self, path: str, payload: dict):
        async with self.session.patch(self.base + path, json=payload,
                                      headers=self.headers()) as response:
            return response.status, await response.json()

    async def await_task(self, task_id: str, timeout: float = 60.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snapshot = self.runner.snapshot(task_id)
            if snapshot is not None and snapshot["state"] in TERMINAL:
                return snapshot
            await asyncio.sleep(0.02)
        self.fail("task %s did not settle" % task_id)

    async def start_batch(self, payload: dict) -> dict:
        status, body = await self.post("/api/discover/start", payload)
        self.assertEqual(status, 202, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["session_id"].startswith("ds-"))
        return body

    async def run_batch(self, payload: dict) -> dict:
        body = await self.start_batch(payload)
        task = await self.await_task(body["task_id"])
        self.assertEqual(task["state"], "done", task.get("message"))
        return task["result"]

    def register_library(self, library_id: str = "lib-a") -> None:
        database = Database(self.root)
        try:
            database.register_library(library_id, "A", str(self.library_dir))
        finally:
            database.close()

    async def await_pipeline(self, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.manager.state not in ("RUNNING", "STOPPING"):
                return
            await asyncio.sleep(0.02)
        self.fail("stage-2 did not settle")


class DiscoverySessionEndpointTests(_ServerCase):
    async def test_sixty_files_now_run_instead_of_hitting_the_old_cap(self):
        paths = self.make_files(60)
        result = await self.run_batch({"file_paths": paths, "offline": True})
        self.assertEqual(result["file_count"], 60)
        self.assertEqual(result["completed_files"], 60)
        self.assertEqual(result["counts"]["total"], 60)
        self.assertEqual(result["records_truncated"], False)
        self.assertTrue(result["session_id"].startswith("ds-"))
        detail = self.store().get_session(result["session_id"])
        self.assertEqual(detail["completed_files"], 60)
        self.assertEqual(detail["status"], "completed")

    async def test_over_the_cap_is_a_400_with_a_readable_message(self):
        with mock.patch("litman.pipeline.orchestrator.MAX_BATCH_FILES", 3):
            status, body = await self.post("/api/discover/start",
                                           {"file_paths": self.make_files(4)})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_BATCH_TOO_MANY")
        self.assertIn("一次最多解析 3 个文件（当前 4 个）", body["detail"])
        staging = self.paths.temp / "ui_discover"
        self.assertEqual(list(staging.glob("*")) if staging.exists() else [], [],
                         "被拒的一批不该在暂存目录留下任何东西")

    async def test_latest_is_a_200_with_found_false_before_anything_ran(self):
        status, body = await self.get("/api/discover/sessions/latest")
        self.assertEqual(status, 200)
        self.assertEqual(body, {"ok": True, "found": False, "session": None})
        status, body = await self.get("/api/discover/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(body["sessions"], [])
        self.assertEqual(body["count"], 0)

    async def test_latest_and_detail_describe_the_run_that_just_happened(self):
        paths = self.make_files(3)
        result = await self.run_batch({"file_paths": paths, "offline": True})
        session_id = result["session_id"]

        status, latest = await self.get("/api/discover/sessions/latest")
        self.assertEqual(status, 200)
        self.assertTrue(latest["found"])
        self.assertEqual(latest["session"]["session_id"], session_id)
        self.assertEqual(latest["session"]["counts"]["total"], 3)
        self.assertEqual(latest["session"]["pending_files"], 0)
        self.assertEqual(latest["session"]["failed_files"], [])

        status, detail = await self.get("/api/discover/sessions/" + session_id)
        self.assertEqual(status, 200)
        session = detail["session"]
        for key in ("session_id", "status", "counts", "tier_counts", "sources",
                    "warnings", "failed_files", "pending_files", "total_files",
                    "completed_files", "resumable", "options", "created_at"):
            self.assertIn(key, session)
        self.assertEqual(session["total_files"], 3)
        self.assertTrue(session["resumable"], "本地路径可以续跑")

        status, listed = await self.get("/api/discover/sessions?limit=5")
        self.assertEqual(status, 200)
        self.assertEqual(listed["count"], 1)

        status, body = await self.get("/api/discover/sessions/ds-does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "E_SESSION_NOT_FOUND")

    async def test_rows_supports_filters_search_and_paging_over_http(self):
        store = self.store()
        session_id = store.create_session(
            [(Path(path), Path(path).name) for path in self.make_files(2)],
            options={"offline": True})
        store.record_file_result(session_id, 1, display_name="p0.txt", records=[
            confirmed("10.8900/a", "Alpha paper", authors=["Zhang, Wei"]),
            review("Beta pending", "Beta pending raw")])
        store.record_file_result(session_id, 2, display_name="p1.txt", records=[
            confirmed("10.8900/b", "Gamma paper", tier="A", decided_by="auto")])

        status, body = await self.get("/api/discover/sessions/%s/rows" % session_id)
        self.assertEqual(status, 200)
        self.assertEqual(body["total"], 3)
        self.assertEqual(body["limit"], 200)
        self.assertEqual(body["counts"]["total"], 3)
        self.assertEqual([row["row_id"] for row in body["rows"]],
                         ["r0001", "r0002", "r0003"])

        queries = {
            "?status=confirmed": 2,
            "?status=review": 1,
            "?tier=A": 1,
            "?only_with_doi=1": 2,
            "?source=p0.txt": 2,
            "?q=gamma": 1,
            "?q=zhang": 1,
            "?adjudication=rejected": 0,
            "?status=confirmed&q=paper&limit=1": 2,
        }
        for suffix, expected in queries.items():
            status, body = await self.get(
                "/api/discover/sessions/%s/rows%s" % (session_id, suffix))
            self.assertEqual(status, 200, body)
            self.assertEqual(body["total"], expected, suffix)

        status, page = await self.get(
            "/api/discover/sessions/%s/rows?offset=1&limit=1" % session_id)
        self.assertEqual([row["row_id"] for row in page["rows"]], ["r0002"])
        self.assertEqual(page["offset"], 1)
        self.assertEqual(page["limit"], 1)

        status, body = await self.get("/api/discover/sessions/ds-nope/rows")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "E_SESSION_NOT_FOUND")

    async def test_patch_confirms_a_row_and_the_next_read_sees_it(self):
        store = self.store()
        session_id = store.create_session([], options={"offline": True})
        store.record_file_result(
            session_id, 1, display_name="a.pdf", records=[
                confirmed("10.8910/one", "Confirmed one"),
                review("Manual target", "Manual target raw"),
            ])
        row_id = store.query_rows(session_id, status="review")["rows"][0]["row_id"]

        status, body = await self.patch(
            "/api/discover/sessions/%s/rows/%s" % (session_id, row_id),
            {"doi": "10.8910/manual", "confirmation_status": "confirmed",
             "decided_by": "human", "tier": "B", "title": "被人工确认"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["row"]["doi"], "10.8910/manual")
        self.assertEqual(body["counts"]["confirmed"], 2)
        self.assertEqual(body["counts"]["review"], 0)
        self.assertEqual(body["tier_counts"]["B"], 1)

        status, reread = await self.get(
            "/api/discover/sessions/%s/rows?q=被人工确认" % session_id)
        self.assertEqual(reread["total"], 1)
        self.assertEqual(reread["rows"][0]["doi"], "10.8910/manual")

        status, body = await self.patch(
            "/api/discover/sessions/%s/rows/r9999" % session_id, {"title": "x"})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "E_ROW_NOT_FOUND")

        status, body = await self.patch(
            "/api/discover/sessions/%s/rows/%s" % (session_id, row_id),
            {"confirmation_status": "not-a-status"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_RECORD_INVALID")

    async def test_export_dois_is_deduped_and_ordered(self):
        store = self.store()
        session_id = store.create_session([], options={"offline": True})
        store.record_file_result(session_id, 1, display_name="a.txt", records=[
            confirmed("10.8920/one"), confirmed("10.8920/two")])
        store.record_file_result(session_id, 2, display_name="b.txt", records=[
            confirmed("10.8920/ONE"), review("Skipped", "Skipped raw")])

        status, body = await self.post(
            "/api/discover/sessions/%s/export-dois" % session_id, {})
        self.assertEqual(status, 200)
        self.assertEqual(body["dois"], ["10.8920/one", "10.8920/two"])
        self.assertEqual(body["count"], 2)

        status, body = await self.post(
            "/api/discover/sessions/%s/export-dois" % session_id,
            {"selection": {"mode": "exclude_row_ids", "row_ids": ["r0001"]}})
        self.assertEqual(status, 200)
        self.assertEqual(body["dois"], ["10.8920/two"])

        status, body = await self.post(
            "/api/discover/sessions/%s/export-dois" % session_id,
            {"selection": {"mode": "bogus"}})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_BAD_SELECTION")

        status, body = await self.post("/api/discover/sessions/ds-nope/export-dois", {})
        self.assertEqual(status, 404)

    async def test_resume_refuses_cleanly_when_there_is_nothing_to_do(self):
        paths = self.make_files(2)
        result = await self.run_batch({"file_paths": paths, "offline": True})
        status, body = await self.post(
            "/api/discover/sessions/%s/resume" % result["session_id"], {})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_SESSION_NOTHING_TO_RESUME")

        status, body = await self.post("/api/discover/sessions/ds-nope/resume", {})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "E_SESSION_NOT_FOUND")

    async def test_resume_refuses_an_upload_session_and_a_moved_file(self):
        form = FormData()
        form.add_field("file", b"10.8930/up\n", filename="up.txt",
                       content_type="text/plain")
        form.add_field("offline", "1")
        async with self.session.post(self.base + "/api/discover/start", data=form,
                                     headers=self.headers()) as response:
            body = await response.json()
            self.assertEqual(response.status, 202, body)
        upload_session = body["session_id"]
        await self.await_task(body["task_id"])
        store = self.store()
        # 上传会话：临时文件随任务一起删了，所以它明确不承诺续跑。
        # 得先造一个真留在 pending 里的失败文件，否则先命中的是"没有待跑文件"。
        store.record_file_error(upload_session, 1, display_name="up.txt",
                                error_detail="never ran")
        status, body = await self.post(
            "/api/discover/sessions/%s/resume" % upload_session,
            {"include_failed": True})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_SESSION_NOT_RESUMABLE")
        self.assertIn("临时文件", body["detail"])

        # 本地路径会话：文件被挪走要说清楚是哪一个。
        moved = self.make_files(1, prefix="moved")
        session_id = store.create_session([(Path(moved[0]), "moved0.txt")])
        Path(moved[0]).unlink()
        status, body = await self.post(
            "/api/discover/sessions/%s/resume" % session_id, {})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_SESSION_NOT_RESUMABLE")
        self.assertIn("moved0.txt", body["detail"])

    async def test_resume_runs_only_the_pending_files_and_merges_everything(self):
        paths = self.make_files(4)
        store = self.store()
        entries = [(Path(path), Path(path).name) for path in paths]
        session_id = store.create_session(entries, options={"offline": True})
        store.record_file_result(session_id, 1, display_name="p0.txt",
                                 records=[record(doi="10.8800/p0")])
        self.assertEqual([item["file_index"] for item in
                          store.get_pending_files(session_id)], [2, 3, 4])

        status, body = await self.post(
            "/api/discover/sessions/%s/resume" % session_id, {})
        self.assertEqual(status, 202, body)
        self.assertEqual(body["session_id"], session_id)
        self.assertEqual(body["resumed_files"], 3)
        self.assertEqual(body["task"]["meta"]["session_id"], session_id)
        task = await self.await_task(body["task_id"])
        self.assertEqual(task["state"], "done", task.get("message"))
        result = task["result"]
        self.assertEqual(result["file_count"], 3, "续跑只碰剩下的三份")
        self.assertEqual(result["session_status"], "completed")
        self.assertEqual(result["pending_files"], 0)
        self.assertEqual(len(result["records"]), 4)
        self.assertEqual(result["records"][0]["row_id"], "r0001")
        self.assertEqual(result["records"][0]["doi"], "10.8800/p0")
        self.assertEqual(store.get_session(session_id)["completed_files"], 4)

    async def test_prepare_by_session_keeps_the_request_body_under_one_kilobyte(self):
        store = self.store()
        session_id = store.create_session([], options={"offline": True})
        store.record_file_result(
            session_id, 1, display_name="a.pdf",
            records=[review("Needs review", "Needs review raw")],
            candidates_list=[[{"doi": "10.8940/cand", "title": "Candidate"}]])
        payload = {"session_id": session_id, "enrich_abstracts": False}
        self.assertLess(len(json.dumps(payload)), 1024,
                        "零 413 的关键：请求体里不再有整批记录")

        status, body = await self.post("/api/discover/adjudicate/prepare", payload)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["session_id"], session_id)
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["decide_count"], 1)
        self.assertEqual(body["remaining"], 0)

        status, missing = await self.post("/api/discover/adjudicate/prepare",
                                          {"session_id": "ds-nope"})
        self.assertEqual(status, 404)
        self.assertEqual(missing["error"], "E_SESSION_NOT_FOUND")

    async def test_apply_writes_the_verdict_back_and_the_cursor_moves(self):
        store = self.store()
        session_id = store.create_session([], options={"offline": True})
        store.record_file_result(
            session_id, 1, display_name="a.pdf",
            records=[review("Needs review", "Needs review raw")],
            candidates_list=[[{"doi": "10.8950/cand", "title": "Candidate",
                               "authors": ["Zhang, Wei"], "year": 2021}]])
        await self.post("/api/discover/adjudicate/prepare",
                        {"session_id": session_id, "enrich_abstracts": False})

        # 结果还没生成是正常状态，不是错误。
        status, body = await self.post("/api/discover/adjudicate/apply",
                                       {"session_id": session_id})
        self.assertEqual(status, 200)
        self.assertFalse(body["found"])
        self.assertEqual(body["applied"], 0)

        from litman.discovery.adjudication import read_adjudication_request

        batch_id = read_adjudication_request(self.root)["batch_id"]
        status, submitted = await self.post("/api/discover/adjudicate/submit", {
            "batch_id": batch_id,
            "decisions": [{"row_id": "r0001", "doi": "10.8950/cand",
                           "reason": "候选元数据一致"}],
        })
        self.assertEqual(status, 200, submitted)
        self.assertEqual(submitted["summary"]["confirmed"], 1)

        status, applied = await self.post("/api/discover/adjudicate/apply",
                                          {"session_id": session_id})
        self.assertEqual(status, 200, applied)
        self.assertTrue(applied["found"])
        self.assertEqual(applied["applied"], 1)
        self.assertEqual(applied["confirmed"], 1)
        self.assertEqual(applied["counts"]["confirmed"], 1)
        row = store.get_row(session_id, "r0001")
        self.assertEqual(row["doi"], "10.8950/cand")
        self.assertEqual(row["decided_by"], "llm")
        self.assertEqual(row["adjudication_verdict"], "confirmed")

        # 游标前进：再 prepare 不会重发已裁决的行。
        status, again = await self.post("/api/discover/adjudicate/prepare",
                                        {"session_id": session_id,
                                         "enrich_abstracts": False})
        self.assertEqual(status, 200)
        self.assertEqual(again["total"], 0)

        status, body = await self.post("/api/discover/adjudicate/apply", {})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_SESSION_REQUIRED")


class SessionDrivenPipelineTests(_ServerCase):
    async def test_pipeline_starts_from_a_session_with_all_confirmed(self):
        self.register_library()
        session_id = await self.make_confirmed_session(3)
        status, body = await self.post("/api/pipeline/start",
                                       {"library_id": "lib-a", "session_id": session_id,
                                        "allow_network": False})
        self.assertEqual(status, 202, body)
        self.assertEqual(body["total"], 3)
        self.assertEqual(body["session_id"], session_id)
        await self.await_pipeline()
        self.assertEqual([item.doi for item in self.executor.calls[-1]["records"]],
                         ["10.8960/c0", "10.8960/c1", "10.8960/c2"])

    async def test_include_and_exclude_selections(self):
        self.register_library()
        session_id = await self.make_confirmed_session(3, extra_review=1)
        store = self.store()
        review_row = store.query_rows(session_id, status="review")["rows"][0]["row_id"]

        status, body = await self.post("/api/pipeline/start", {
            "library_id": "lib-a", "session_id": session_id,
            "selection": {"mode": "include_row_ids", "row_ids": ["r0001", review_row]},
            "allow_network": False})
        self.assertEqual(status, 400, "点名里带着未确认的行必须沿用旧校验")
        self.assertEqual(body["error"], "E_RECORD_UNCONFIRMED")
        await self.await_pipeline()

        status, body = await self.post("/api/pipeline/start", {
            "library_id": "lib-a", "session_id": session_id,
            "selection": {"mode": "include_row_ids", "row_ids": ["r0001", "r0002"]},
            "allow_network": False})
        self.assertEqual(status, 202, body)
        self.assertEqual(body["total"], 2)
        await self.await_pipeline()

        status, body = await self.post("/api/pipeline/start", {
            "library_id": "lib-a", "session_id": session_id,
            "selection": {"mode": "exclude_row_ids", "row_ids": ["r0001"]},
            "allow_network": False})
        self.assertEqual(status, 202, body)
        self.assertEqual(body["total"], 2, "排除一条已确认，剩两条")
        await self.await_pipeline()
        self.assertEqual([item.doi for item in self.executor.calls[-1]["records"]],
                         ["10.8960/c1", "10.8960/c2"])

    async def test_a_session_without_usable_rows_is_a_clean_400(self):
        self.register_library()
        store = self.store()
        session_id = store.create_session([], options={"offline": True})
        store.record_file_result(session_id, 1, display_name="a.pdf",
                                 records=[review("Only pending", "Only pending raw")])
        status, body = await self.post("/api/pipeline/start",
                                       {"library_id": "lib-a", "session_id": session_id})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_BAD_RECORDS")

        status, body = await self.post("/api/pipeline/start",
                                       {"library_id": "lib-a", "session_id": "ds-nope"})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "E_SESSION_NOT_FOUND")

        status, body = await self.post("/api/pipeline/start", {
            "library_id": "lib-a", "session_id": session_id,
            "selection": {"mode": "include_row_ids", "row_ids": ["r0001"]}})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_RECORD_UNCONFIRMED",
                         "点名里带着未确认的行必须沿用旧校验")

    async def test_sixteen_hundred_rows_start_without_a_413(self):
        self.register_library()
        rows = [confirmed("10.8970/r%04d" % index, "Row %d" % index)
                for index in range(1600)]
        store = self.store()
        session_id = store.create_session([], options={"offline": True})
        store.record_file_result(session_id, 1, display_name="huge.json", records=rows)

        status, body = await self.post("/api/pipeline/start",
                                       {"library_id": "lib-a", "session_id": session_id,
                                        "allow_network": False})
        self.assertEqual(status, 202, body)
        self.assertEqual(body["total"], 1600)
        await self.await_pipeline()
        self.assertEqual(len(self.executor.calls[-1]["records"]), 1600)

    async def test_the_legacy_records_path_still_accepts_a_two_mebibyte_body(self):
        self.register_library()
        rows = [confirmed("10.8980/l%04d" % index, "Legacy %d" % index,
                          raw_citation="x" * 1200) for index in range(1600)]
        payload = json.dumps({"library_id": "lib-a", "records": rows,
                              "allow_network": False})
        self.assertGreater(len(payload), 2 * 1024 * 1024,
                           "这条用例要证明的正是超过 aiohttp 默认 1 MiB 的情形")
        async with self.session.post(
                self.base + "/api/pipeline/start",
                # 直接塞 bytes 会让 aiohttp 丢一条 "large body with raw bytes"
                # 的 ResourceWarning，换成流式载荷才是它推荐的用法。
                data=io.BytesIO(payload.encode("utf-8")),
                headers=dict(self.headers(), **{"Content-Type": "application/json"})) as response:
            body = await response.json()
            self.assertNotEqual(response.status, 413)
            self.assertEqual(response.status, 202, body)
            self.assertEqual(body["total"], 1600)
        await self.await_pipeline()

    async def test_a_huge_result_is_truncated_for_transport_but_fully_stored(self):
        paths = self.make_files(5)
        with mock.patch("litman.pipeline.orchestrator.INLINE_RECORDS_LIMIT", 3):
            result = await self.run_batch({"file_paths": paths, "offline": True})
        self.assertEqual(result["records_truncated"], True)
        self.assertEqual(result["total_records"], 5)
        self.assertEqual(len(result["records"]), 3, "只内联前 3 条做即时预览")
        self.assertEqual(self.store().query_rows(result["session_id"])["total"], 5,
                         "库里是完整的五行，分页接口照旧取回全部")

    async def make_confirmed_session(self, count: int, *, extra_review: int = 0) -> str:
        store = self.store()
        session_id = store.create_session([], options={"offline": True})
        rows = [confirmed("10.8960/c%d" % index, "Confirmed %d" % index)
                for index in range(count)]
        rows += [review("Pending %d" % index, "Pending %d raw" % index)
                 for index in range(extra_review)]
        store.record_file_result(session_id, 1, display_name="in.json", records=rows)
        return session_id


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
