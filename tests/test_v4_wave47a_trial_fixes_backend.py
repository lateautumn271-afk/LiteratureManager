"""V4.3.1 Wave 47A：实测缺陷修复（纯后端）。

两件在生产上真的发生过的事，测试也按故障写：

1. **Stage-3「状态是 SUCCESS、归档文件却已经不在盘上」的僵尸条目移不掉。**
   ``collect_unresolved`` 把它们留在待补齐清单里，可 ``dismiss_job_items`` 一刀切
   拒绝改 ``SUCCESS``，于是「移除」/「清空未完成」永远是 ``dismissed: 0``。修法不是
   放开所有 ``SUCCESS``，而是只把 ``collect_unresolved`` 认定"盘上没有归档"的那些
   id 放进白名单（``allow_success_ids``）；盘上确有 PDF 的 ``SUCCESS`` 依旧不可动。
2. **「从文献库移除选中文献记录」只删数据库索引，绝不删磁盘 PDF。**
   ``remove_library_works`` / ``POST /api/libraries/{lib_id}/works/remove`` 摘掉本库
   的 ``work_files`` 与本库不再被引用的 ``files``，只清全库都无人引用的孤儿
   ``works``（跨库共享的 work 原样保留），并显式清 ``identity_evidence``；磁盘上的
   PDF 字节与 mtime 不变，返回值里 ``disk_touched`` 恒为 ``False``。

全程离线：没有真实网络，也不读任何真实用户目录。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.db import DatabaseError  # noqa: E402
from litman.db.database import Database  # noqa: E402
from litman.portable import init_portable_root  # noqa: E402
from litman.reporting import collect_unresolved  # noqa: E402
from litman.server import db_access, library_api, library_browse_api, stage3_bridge  # noqa: E402

DOI_LIVE = "10.1038/nature14539"
DOI_GHOST = "10.1016/j.cell.2020.01.001"
DOI_FAILED = "10.1093/bioinformatics/btaa000"
DOI_OTHER = "10.1126/science.abc1234"


class _Box:
    """一个最小的便携根 + 一个库目录（与 Wave 25 夹具同形）。"""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "portable"
        self.lib = self.tmp / "library"
        init_portable_root(self.root)
        self.lib.mkdir(parents=True, exist_ok=True)

    def cleanup(self) -> None:
        self._tmp.cleanup()


class _Fixtures(unittest.TestCase):
    """临时目录 + 唯一一个数据库连接；API 用例通过 ``release_db`` 让位。"""

    def setUp(self) -> None:
        self.box = _Box()
        self.root = self.box.root
        self.lib = self.box.lib
        self.addCleanup(self.box.cleanup)
        self._database: Database | None = None

    def db(self) -> Database:
        if self._database is None:
            self._database = Database(self.root)
            self.addCleanup(self._database.close)
        return self._database

    def release_db(self) -> None:
        database, self._database = self._database, None
        if database is not None:
            database.close()

    # -- helpers -----------------------------------------------------------

    def _count(self, database: Database, sql: str, params=()) -> int:
        return int(database._conn.execute(sql, params).fetchone()[0])

    def _seed_pdf(self, name: str, payload: bytes) -> Path:
        path = self.lib / name
        path.write_bytes(payload)
        return path

    def _work_states(self, database: Database, job_id: int) -> dict:
        return {row["id"]: row for row in database.list_job_items(job_id)}


# --------------------------------------------------------------------------- #
# 任务 1：Stage-3 僵尸 SUCCESS 条目
# --------------------------------------------------------------------------- #


class DismissZombieSuccess(_Fixtures):
    """一个作业里：真 SUCCESS（盘上有 PDF）、两条僵尸 SUCCESS、一条 FAILED。"""

    def setUp(self) -> None:
        super().setUp()
        self.seed_job()

    def seed_job(self) -> None:
        database = self.db()
        database.register_library("lib-a", "A", str(self.lib))

        live_pdf = self._seed_pdf("live.pdf", b"%PDF-1.4\nlive payload\n")
        self.work_live = database.upsert_work(
            doi=DOI_LIVE, title="A live paper", first_author_family="Smith", year=2020)
        self.work_ghost = database.upsert_work(
            doi=DOI_GHOST, title="A ghost paper", first_author_family="Lee", year=2021)
        self.work_fp = database.upsert_work(
            title="中文无 DOI 文献", first_author_family="张三", year=2024)
        self.fp_key = database._conn.execute(
            "SELECT fingerprint FROM works WHERE id = ?", (self.work_fp,)).fetchone()[0]

        live_file = database.upsert_file(
            library_id="lib-a", rel_path=live_pdf.name,
            size_bytes=live_pdf.stat().st_size, sha256="a" * 64)
        database.link_work_file(self.work_live, live_file, "lib-a")
        # 两条僵尸：files / work_files 行都在，盘上却没有对应的 PDF。
        ghost_file = database.upsert_file(
            library_id="lib-a", rel_path="ghost-doi.pdf", size_bytes=1234, sha256="b" * 64)
        database.link_work_file(self.work_ghost, ghost_file, "lib-a")
        ghost_fp_file = database.upsert_file(
            library_id="lib-a", rel_path="ghost-fp.pdf", size_bytes=4321, sha256="c" * 64)
        database.link_work_file(self.work_fp, ghost_fp_file, "lib-a")

        job = database.create_job("lib-a", "DOWNLOAD")
        self.job_id = job
        self.ids = {
            "live": database.add_job_item(job, DOI_LIVE),
            "ghost": database.add_job_item(job, DOI_GHOST),
            "ghost_fp": database.add_job_item(job, self.fp_key),
            "failed": database.add_job_item(job, DOI_FAILED),
        }
        database.update_item_stage(self.ids["live"], "DONE", state="SUCCESS", verified=True)
        database.update_item_stage(self.ids["ghost"], "ARCHIVE", state="SUCCESS",
                                   verified=True)
        database.update_item_stage(self.ids["ghost_fp"], "ARCHIVE", state="SUCCESS",
                                   verified=True)
        database.update_item_stage(self.ids["failed"], "FAIL", state="FAILED",
                                   error_code="E_PAYWALL")

    def _post(self, *bodies: dict):
        app = web.Application()
        stage3_bridge.add_routes(app, stage3_bridge.Stage3Bridge(self.root))

        async def run():
            client = TestClient(TestServer(app))
            await client.start_server()
            answers = []
            try:
                for body in bodies:
                    response = await client.post(
                        "/api/stage3/unresolved/dismiss", json=body)
                    answers.append((response.status, await response.json()))
            finally:
                await client.close()
            return answers

        return asyncio.run(run())

    def _assert_live_untouched(self, database: Database) -> None:
        row = self._work_states(database, self.job_id)[self.ids["live"]]
        self.assertEqual(row["state"], "SUCCESS", "盘上有归档 PDF 的 SUCCESS 永远不可动")

    def test_the_collector_reports_both_ghosts_as_unresolved(self) -> None:
        collected = collect_unresolved(self.db(), self.job_id)
        self.assertEqual(collected["unresolved_count"], 3)
        self.assertEqual(collected["success_rows"], 1)
        by_id = {item["job_item_id"]: item for item in collected["items"]}
        self.assertEqual(by_id[self.ids["ghost"]]["state"], "SUCCESS")
        self.assertEqual(by_id[self.ids["ghost_fp"]]["state"], "SUCCESS")
        self.assertEqual(by_id[self.ids["ghost_fp"]]["work_key"], self.fp_key)
        self.assertNotIn(self.ids["live"], by_id)

    def test_dismiss_by_job_item_ids_removes_the_ghosts(self) -> None:
        before = self._work_states(self.db(), self.job_id)
        self.release_db()
        [(status, body)] = self._post({
            "job_id": self.job_id,
            "job_item_ids": [self.ids["ghost"], self.ids["ghost_fp"], self.ids["failed"]],
        })
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["dismissed"], 3)
        self.assertEqual(sorted(body["dismissed_ids"]),
                         sorted([self.ids["ghost"], self.ids["ghost_fp"], self.ids["failed"]]))
        self.assertEqual(body["unresolved_count"], 0)
        self.assertEqual(body["skipped_rows"], 3)

        database = self.db()
        states = self._work_states(database, self.job_id)
        for key in ("ghost", "ghost_fp", "failed"):
            self.assertEqual(states[self.ids[key]]["state"], "SKIPPED")
        self._assert_live_untouched(database)
        # 审计线索原样保留：stage 与 error_code 一列都没被改写。
        for key in ("ghost", "ghost_fp", "failed"):
            self.assertEqual(states[self.ids[key]]["stage"], before[self.ids[key]]["stage"])
            self.assertEqual(states[self.ids[key]]["error_code"],
                             before[self.ids[key]]["error_code"])
        # 放弃条目不动 works / work_files（只是索引里的作业状态）。
        self.assertEqual(self._count(database, "SELECT COUNT(*) FROM works"), 3)
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM work_files WHERE library_id = 'lib-a'"),
            3)

    def test_dismiss_by_dois_with_namespaced_fp_key(self) -> None:
        self.release_db()
        [(status, body)] = self._post({
            "job_id": self.job_id,
            "dois": [DOI_GHOST.upper(), "FP:" + self.fp_key.split(":", 1)[1].upper(),
                     DOI_FAILED],
        })
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["dismissed"], 3)
        self.assertEqual(sorted(body["dismissed_ids"]),
                         sorted([self.ids["ghost"], self.ids["ghost_fp"], self.ids["failed"]]))
        self.assertEqual(body["unresolved_count"], 0)

        database = self.db()
        states = self._work_states(database, self.job_id)
        for key in ("ghost", "ghost_fp", "failed"):
            self.assertEqual(states[self.ids[key]]["state"], "SKIPPED")
        self._assert_live_untouched(database)
        self.assertEqual(states[self.ids["failed"]]["error_code"], "E_PAYWALL")
        self.assertEqual(states[self.ids["failed"]]["stage"], "FAIL")

    def test_dismiss_all_clears_ghosts_but_not_the_live_success(self) -> None:
        self.release_db()
        [(status, body)] = self._post({"job_id": self.job_id, "dismiss_all": True})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["dismissed"], 3)
        self.assertEqual(body["unresolved_count"], 0)
        self.assertEqual(body["skipped_rows"], 3)

        database = self.db()
        states = self._work_states(database, self.job_id)
        self.assertEqual(states[self.ids["live"]]["state"], "SUCCESS")
        for key in ("ghost", "ghost_fp", "failed"):
            self.assertEqual(states[self.ids[key]]["state"], "SKIPPED")

    def test_dismissing_one_ghost_keeps_the_rest_and_stays_idempotent(self) -> None:
        self.release_db()
        first, second = self._post(
            {"job_id": self.job_id, "job_item_ids": [self.ids["ghost"]]},
            {"job_id": self.job_id, "job_item_ids": [self.ids["ghost"]]})
        self.assertEqual(first[0], 200)
        self.assertEqual(first[1]["dismissed"], 1)
        self.assertEqual(first[1]["unresolved_count"], 2)
        self.assertEqual(second[0], 200)
        self.assertEqual(second[1]["dismissed"], 0, "SKIPPED 幂等，不重复计数")

        database = self.db()
        states = self._work_states(database, self.job_id)
        self.assertEqual(states[self.ids["ghost"]]["state"], "SKIPPED")
        self.assertEqual(states[self.ids["ghost_fp"]]["state"], "SUCCESS")
        self.assertEqual(states[self.ids["failed"]]["state"], "FAILED")
        self._assert_live_untouched(database)

    def test_direct_database_call_without_allow_list_keeps_old_behaviour(self) -> None:
        database = self.db()
        out = database.dismiss_job_items(
            self.job_id, job_item_ids=[self.ids["ghost"], self.ids["live"]])
        self.assertEqual(out["dismissed"], 0, "不传 allow_success_ids 时 SUCCESS 依旧不可改")
        self.assertEqual(self._work_states(database, self.job_id)[self.ids["ghost"]]["state"],
                         "SUCCESS")
        self.assertEqual(self._work_states(database, self.job_id)[self.ids["live"]]["state"],
                         "SUCCESS")

    def test_direct_database_call_with_allow_list_and_selector_scoping(self) -> None:
        database = self.db()
        # 白名单只放 ghost，选择器只点 failed → 不该把 ghost 顺带改掉。
        scoped = database.dismiss_job_items(
            self.job_id, job_item_ids=[self.ids["failed"]],
            allow_success_ids=[self.ids["ghost"]])
        self.assertEqual(scoped["dismissed"], 1)
        self.assertEqual(scoped["job_item_ids"], [self.ids["failed"]])
        self.assertEqual(self._work_states(database, self.job_id)[self.ids["ghost"]]["state"],
                         "SUCCESS")

        out = database.dismiss_job_items(
            self.job_id, job_item_ids=[self.ids["ghost"]],
            allow_success_ids=[self.ids["ghost"], self.ids["ghost"],
                               "not-an-int", None, True, -3])
        self.assertEqual(out["dismissed"], 1)
        self.assertEqual(out["job_item_ids"], [self.ids["ghost"]])
        states = self._work_states(database, self.job_id)
        self.assertEqual(states[self.ids["ghost"]]["state"], "SKIPPED")
        self.assertEqual(states[self.ids["live"]]["state"], "SUCCESS")


# --------------------------------------------------------------------------- #
# 任务 2：从文献库移除文献记录（数据库层）
# --------------------------------------------------------------------------- #


class RemoveLibraryWorksDatabase(_Fixtures):
    def setUp(self) -> None:
        super().setUp()
        database = self.db()
        database.register_library("lib-a", "A", str(self.lib))
        self.lib_b = self.box.tmp / "library_b"
        self.lib_b.mkdir(parents=True, exist_ok=True)
        database.register_library("lib-b", "B", str(self.lib_b))

        # 1) 文件行在、盘上没有 PDF
        self.work_ghost = database.upsert_work(
            doi=DOI_GHOST, title="Ghost Record", first_author_family="Ghost", year=2022)
        ghost_file = database.upsert_file(
            library_id="lib-a", rel_path="ghost.pdf", size_bytes=2048, sha256="d" * 64)
        database.link_work_file(self.work_ghost, ghost_file, "lib-a")

        # 2) 正常文献：PDF 真在盘上
        self.pdf_present = self._seed_pdf("present.pdf", b"%PDF-1.4\npresent body\n")
        self.work_present = database.upsert_work(
            doi=DOI_LIVE, title="Present Record", first_author_family="Smith", year=2020)
        present_file = database.upsert_file(
            library_id="lib-a", rel_path=self.pdf_present.name,
            size_bytes=self.pdf_present.stat().st_size, sha256="e" * 64,
            mtime_ns=self.pdf_present.stat().st_mtime_ns)
        database.link_work_file(self.work_present, present_file, "lib-a")

        # 3) 没被选中的邻居：必须原样保留
        self.pdf_other = self._seed_pdf("other.pdf", b"%PDF-1.4\nother body\n")
        self.work_other = database.upsert_work(
            doi=DOI_OTHER, title="Other Record", first_author_family="Other", year=2019)
        other_file = database.upsert_file(
            library_id="lib-a", rel_path=self.pdf_other.name,
            size_bytes=self.pdf_other.stat().st_size, sha256="f" * 64)
        database.link_work_file(self.work_other, other_file, "lib-a")

        for work_id in (self.work_ghost, self.work_present, self.work_other):
            database.record_identity_evidence(
                work_id, "MATCHED_BY_DOI", {"source": "test", "work": work_id})

    def _count(self, database: Database, sql: str, params=()) -> int:
        return int(database._conn.execute(sql, params).fetchone()[0])

    def test_removes_index_rows_and_leaves_disk_bytes_and_mtime_alone(self) -> None:
        database = self.db()
        before_stat = self.pdf_present.stat()
        before_bytes = self.pdf_present.read_bytes()
        before_other_bytes = self.pdf_other.read_bytes()

        result = database.remove_library_works(
            "lib-a", [self.work_ghost, self.work_present, self.work_present])

        self.assertEqual(result["library_id"], "lib-a")
        self.assertFalse(result["disk_touched"])
        self.assertEqual(result["unlinked"], 2)
        self.assertEqual(result["removed_files"], 2)
        self.assertEqual(result["removed_works"], 2)
        self.assertEqual(sorted(result["removed_work_ids"]),
                         sorted([self.work_ghost, self.work_present]))
        self.assertEqual(sorted(result["deleted_orphan_work_ids"]),
                         sorted([self.work_ghost, self.work_present]))
        self.assertEqual(result["missing_work_ids"], [])

        self.assertEqual(
            self._count(database,
                        "SELECT COUNT(*) FROM work_files WHERE work_id IN (?, ?)",
                        (self.work_ghost, self.work_present)), 0)
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM files WHERE rel_path IN (?, ?)",
                        ("ghost.pdf", "present.pdf")), 0)
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM works WHERE id IN (?, ?)",
                        (self.work_ghost, self.work_present)), 0)
        self.assertEqual(
            self._count(database,
                        "SELECT COUNT(*) FROM identity_evidence WHERE work_id IN (?, ?)",
                        (self.work_ghost, self.work_present)), 0)

        # 邻居与它的证据、链接、文件行全在。
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM works WHERE id = ?",
                        (self.work_other,)), 1)
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM identity_evidence WHERE work_id = ?",
                        (self.work_other,)), 1)
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM work_files WHERE work_id = ?",
                        (self.work_other,)), 1)
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM files WHERE rel_path = ?",
                        (self.pdf_other.name,)), 1)

        # 磁盘：字节与 mtime 一个都没动。
        after_stat = self.pdf_present.stat()
        self.assertEqual(self.pdf_present.read_bytes(), before_bytes)
        self.assertEqual(after_stat.st_size, before_stat.st_size)
        self.assertEqual(after_stat.st_mtime_ns, before_stat.st_mtime_ns)
        self.assertEqual(self.pdf_other.read_bytes(), before_other_bytes)

    def test_fts_indexes_no_longer_return_the_removed_works(self) -> None:
        database = self.db()
        tables = {row[0] for row in database._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertIn("works_fts", tables)
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM works_fts WHERE rowid = ?",
                        (self.work_present,)), 1)

        database.remove_library_works("lib-a", [self.work_present])

        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM works_fts WHERE rowid = ?",
                        (self.work_present,)), 0)
        if "works_fts_cjk" in tables:
            self.assertEqual(
                self._count(database, "SELECT COUNT(*) FROM works_fts_cjk WHERE rowid = ?",
                            (self.work_present,)), 0)
        # MATCH 也搜不到已清掉的题名。
        hits = database._conn.execute(
            "SELECT rowid FROM works_fts WHERE works_fts MATCH ?", ('"Present"',)).fetchall()
        self.assertNotIn(self.work_present, [int(row[0]) for row in hits])

    def test_shared_work_across_libraries_survives_untouched(self) -> None:
        database = self.db()
        pdf_b = self.lib_b / "shared-copy.pdf"
        pdf_b.write_bytes(b"%PDF-1.4\ncopy in b\n")
        file_b = database.upsert_file(
            library_id="lib-b", rel_path=pdf_b.name,
            size_bytes=pdf_b.stat().st_size, sha256="e" * 64)
        database.link_work_file(self.work_present, file_b, "lib-b")

        result = database.remove_library_works("lib-a", [self.work_present])

        self.assertEqual(result["unlinked"], 1)
        self.assertEqual(result["removed_files"], 1)
        self.assertEqual(result["removed_works"], 0)
        self.assertEqual(result["deleted_orphan_work_ids"], [])

        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM works WHERE id = ?",
                        (self.work_present,)), 1)
        self.assertEqual(
            self._count(database,
                        "SELECT COUNT(*) FROM work_files"
                        " WHERE work_id = ? AND library_id = 'lib-b'",
                        (self.work_present,)), 1)
        self.assertEqual(
            self._count(database,
                        "SELECT COUNT(*) FROM work_files"
                        " WHERE work_id = ? AND library_id = 'lib-a'",
                        (self.work_present,)), 0)
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM files WHERE id = ?", (file_b,)), 1)
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM files WHERE library_id = 'lib-a'"
                                   " AND rel_path = ?", (self.pdf_present.name,)), 0)
        # lib-b 的 PDF 与文献证据都在。
        self.assertTrue(pdf_b.is_file())
        self.assertEqual(
            self._count(database, "SELECT COUNT(*) FROM identity_evidence WHERE work_id = ?",
                        (self.work_present,)), 1)

    def test_partial_missing_ids_are_reported_and_empty_list_is_a_noop(self) -> None:
        database = self.db()
        result = database.remove_library_works("lib-a", [self.work_other, 999999])
        self.assertEqual(result["removed_work_ids"], [self.work_other])
        self.assertEqual(result["missing_work_ids"], [999999])
        self.assertEqual(result["removed_works"], 1)

        empty = database.remove_library_works("lib-a", [])
        self.assertEqual(empty["unlinked"], 0)
        self.assertEqual(empty["removed_files"], 0)
        self.assertEqual(empty["removed_works"], 0)
        self.assertEqual(empty["removed_work_ids"], [])
        self.assertEqual(empty["deleted_orphan_work_ids"], [])
        self.assertEqual(empty["missing_work_ids"], [])
        self.assertFalse(empty["disk_touched"])

        gone = database.remove_library_works("lib-a", [888888])
        self.assertEqual(gone["missing_work_ids"], [888888])
        self.assertEqual(gone["unlinked"], 0)

    def test_unknown_library_raises_library_missing(self) -> None:
        with self.assertRaises(DatabaseError) as ctx:
            self.db().remove_library_works("no-such-lib", [self.work_other])
        self.assertEqual(ctx.exception.code, "E_LIBRARY_MISSING")


# --------------------------------------------------------------------------- #
# 任务 2：HTTP 路由
# --------------------------------------------------------------------------- #


class RemoveLibraryWorksRoute(_Fixtures):
    def setUp(self) -> None:
        super().setUp()
        database = self.db()
        database.register_library("lib-a", "A", str(self.lib))
        self.pdf = self._seed_pdf("kept.pdf", b"%PDF-1.4\nkept on disk\n")
        self.work_one = database.upsert_work(
            doi=DOI_LIVE, title="Route Record One", first_author_family="One", year=2020)
        self.work_two = database.upsert_work(
            doi=DOI_GHOST, title="Route Record Two", first_author_family="Two", year=2021)
        self.work_three = database.upsert_work(
            doi=DOI_OTHER, title="Route Record Three", first_author_family="Three", year=2022)
        file_one = database.upsert_file(
            library_id="lib-a", rel_path=self.pdf.name,
            size_bytes=self.pdf.stat().st_size, sha256="a" * 64)
        database.link_work_file(self.work_one, file_one, "lib-a")
        file_two = database.upsert_file(
            library_id="lib-a", rel_path="absent.pdf", size_bytes=10, sha256="b" * 64)
        database.link_work_file(self.work_two, file_two, "lib-a")
        file_three = database.upsert_file(
            library_id="lib-a", rel_path="stay.pdf", size_bytes=11, sha256="c" * 64)
        database.link_work_file(self.work_three, file_three, "lib-a")

    def _post(self, *bodies, lib_id: str = "lib-a"):
        app = web.Application()
        library_api.add_routes(app, self.root, opener=lambda path: None)

        async def run():
            client = TestClient(TestServer(app))
            await client.start_server()
            answers = []
            try:
                for item in bodies:
                    if isinstance(item, str):
                        response = await client.post(
                            "/api/libraries/%s/works/remove" % lib_id,
                            data=item.encode("utf-8"),
                            headers={"Content-Type": "application/json"})
                    else:
                        response = await client.post(
                            "/api/libraries/%s/works/remove" % lib_id, json=item)
                    answers.append((response.status, await response.json()))
            finally:
                await client.close()
            return answers

        self.release_db()
        return asyncio.run(run())

    def test_route_is_mounted_in_the_library_facade(self) -> None:
        app = web.Application()
        library_api.add_routes(app, self.root, opener=lambda path: None)
        table = {(route.method, route.resource.canonical) for route in app.router.routes()}
        self.assertIn(("POST", "/api/libraries/{lib_id}/works/remove"), table)
        self.assertTrue(hasattr(library_api, "_remove_library_works"))
        self.assertTrue(hasattr(library_api, "_remove_library_works_payload"))

    def test_removes_selected_records_and_keeps_the_pdf(self) -> None:
        before = self.pdf.stat()
        before_bytes = self.pdf.read_bytes()
        [(status, body)] = self._post({"work_ids": [self.work_one, self.work_two]})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["library_id"], "lib-a")
        self.assertEqual(body["unlinked"], 2)
        self.assertEqual(body["removed_files"], 2)
        self.assertEqual(body["removed_works"], 2)
        self.assertEqual(sorted(body["removed_work_ids"]),
                         sorted([self.work_one, self.work_two]))
        self.assertFalse(body["disk_touched"])

        after = self.pdf.stat()
        self.assertEqual(self.pdf.read_bytes(), before_bytes)
        self.assertEqual(after.st_size, before.st_size)
        self.assertEqual(after.st_mtime_ns, before.st_mtime_ns)

        database = self.db()
        self.assertEqual(self._count(
            database, "SELECT COUNT(*) FROM works WHERE id IN (?, ?)",
            (self.work_one, self.work_two)), 0)
        self.assertEqual(self._count(
            database, "SELECT COUNT(*) FROM works WHERE id = ?", (self.work_three,)), 1)
        self.assertEqual(self._count(
            database, "SELECT COUNT(*) FROM work_files WHERE library_id = 'lib-a'"), 1)

    def test_partial_missing_work_id_is_not_an_error(self) -> None:
        [(status, body)] = self._post({"work_ids": [self.work_three, 424242]})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["removed_work_ids"], [self.work_three])
        self.assertEqual(body["missing_work_ids"], [424242])

    def test_bad_input_shapes_are_rejected_with_400(self) -> None:
        cases = [
            {},
            {"work_ids": []},
            {"work_ids": [0]},
            {"work_ids": [-1]},
            {"work_ids": [True]},
            {"work_ids": [1.5]},
            {"work_ids": ["not-a-number"]},
            {"work_ids": [1, 2, None]},
            {"work_ids": "1,2"},
        ]
        answers = self._post(*cases)
        for (status, body), case in zip(answers, cases):
            self.assertEqual(status, 400, case)
            self.assertFalse(body["ok"], case)
            self.assertEqual(body["error"], "E_BAD_INPUT", case)
        # 一条都没被误删。
        database = self.db()
        self.assertEqual(self._count(database, "SELECT COUNT(*) FROM works"), 3)

    def test_list_over_the_cap_is_rejected(self) -> None:
        too_many = list(range(1, library_browse_api.REMOVE_WORKS_LIMIT + 2))
        [(status, body)] = self._post({"work_ids": too_many})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_BAD_INPUT")

    def test_unknown_library_is_404(self) -> None:
        [(status, body)] = self._post({"work_ids": [self.work_one]}, lib_id="no-such-lib")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "E_LIBRARY_MISSING")
        self.assertTrue(self.pdf.is_file())

    def test_malformed_json_is_400(self) -> None:
        [(status, body)] = self._post("{ not json")
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_BAD_JSON")

    def test_busy_database_returns_409(self) -> None:
        with mock.patch.object(db_access, "maintenance_busy", return_value=True):
            [(status, body)] = self._post({"work_ids": [self.work_one]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "E_DB_BUSY")
        self.assertTrue(body["busy"])
        self.assertEqual(
            self._count(self.db(), "SELECT COUNT(*) FROM works WHERE id = ?",
                        (self.work_one,)), 1)

    def test_workers_never_call_filesystem_deletions(self) -> None:
        # 注意：返回值里有一个计数器键叫 ``unlinked``，字面上含 "unlink"，那是
        # "解绑了几条 work_files 关联"不是文件系统调用——护栏因此钉的是调用形态。
        forbidden = (".unlink(", "unlink(", "os.remove", "os.rmdir",
                     "shutil.rmtree", "send2trash", "rmtree")
        for func in (Database.remove_library_works,
                     library_browse_api._remove_library_works_payload,
                     library_browse_api._remove_library_works):
            source = inspect.getsource(func).lower()
            for token in forbidden:
                self.assertNotIn(token, source, "%s 不应出现 %s" % (func.__name__, token))


if __name__ == "__main__":
    unittest.main()
