"""V4.3 Wave 34：前后端持久化发现会话流全面打通。

Wave 33A 只把**后端**做完了（会话库、2000 上限、零 413 通道）。这一波验收的是
「前端真的用上了」——所以分成两块：

1. **前端静态与契约测试**：常量、接口调用、请求体形状、i18n、CSS 天花板。
   这一块全是字符串断言，因为界面代码被十几条旧测试按字面量钉死，改一个符号
   就可能让某条历史契约变红——先把"新通道确实接上了"钉住，再谈别的。
2. **真实 aiohttp 全链路大尺度集成测试**：220 份文件、3,000 条引文（1,600 已确认
   + 1,400 待核实），从批量发现一路走到 Stage-2 启动与 DOI 导出，并在每一步
   断言请求体大小与状态码——**零 413 是这一波的核心承诺，不能只靠"看起来通了"**。

全程离线：发现一律 ``offline=True`` + ``use_grobid=False``；裁决里只有「有候选白名单
的择一」与「明确给不出 DOI 的拒绝」两条路，都不过网；Stage-2 用注入的假执行器。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
UI = REPO / "ui"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)
from tests.ui_source import read_page_source  # noqa: E402

from aiohttp import ClientSession  # noqa: E402

# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402

from litman.db import Database  # noqa: E402
from litman.discovery import adjudication  # noqa: E402
from litman.pipeline.discovery_store import DiscoverySessionStore  # noqa: E402
from litman.pipeline.orchestrator import PipelineResult  # noqa: E402
from litman.portable import init_portable_root  # noqa: E402
from litman.server.app import start_server  # noqa: E402
from litman.server.pipeline_manager import PipelineManager  # noqa: E402
from litman.server.task_runner import TASKS, TERMINAL  # noqa: E402

TOKEN_HEADER = "X-Litman-Token"

# 这一波的规模口径。改这里等于改验收标准，不要为了跑快而调小。
DOI_FILES = 80
DOIS_PER_FILE = 20
RAW_FILES = 140
RAW_PER_FILE = 10
CONFIRMED_TOTAL = DOI_FILES * DOIS_PER_FILE          # 1600
REVIEW_TOTAL = RAW_FILES * RAW_PER_FILE              # 1400
RECORD_TOTAL = CONFIRMED_TOTAL + REVIEW_TOTAL        # 3000
BATCH_FILES = DOI_FILES + RAW_FILES                  # 220


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. 前端静态与契约
# --------------------------------------------------------------------------- #


class Wave34FrontendBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.discover = read_page_source(UI / "src" / "pages" / "DiscoverPage.tsx")
        cls.library = read_page_source(UI / "src" / "pages" / "LibraryPage.tsx")
        cls.acquire = read_page_source(UI / "src" / "pages" / "AcquirePage.tsx")
        cls.app = _read(UI / "src" / "App.tsx")
        cls.api = _read(UI / "src" / "api.ts")
        cls.types = read_types(UI / "src" / "types.ts")
        cls.en = _read(UI / "src" / "i18n" / "en.ts")


class CapConstantTests(Wave34FrontendBase):
    def test_both_front_end_caps_match_the_back_end_two_thousand(self) -> None:
        self.assertIn("const MAX_STAGE_FILES = 2000;", self.discover)
        self.assertIn("const MAX_BATCH_FILES = 2000;", self.library)

    def test_the_fifty_cap_walls_are_gone(self) -> None:
        self.assertNotIn("MAX_STAGE_FILES = 50", self.discover)
        self.assertNotIn("MAX_BATCH_FILES = 50", self.library)

    def test_the_two_unrelated_fifties_were_not_touched(self) -> None:
        """Zotero 实时直推 50 篇、OpenAlex 50 条/批是另外两件事，抬上限时最容易误伤。"""
        self.assertIn("实时直推一次最多 50 篇", self.library)
        self.assertIn("OpenAlex 50 条/批", self.library)


class DiscoverSessionWiringTests(Wave34FrontendBase):
    def test_every_session_endpoint_has_a_caller(self) -> None:
        for token in (
            "api.discoverSessionLatest()",
            "api.discoverSessionRows(",
            "api.resumeSession(",
            "api.patchSessionRow(",
            "api.exportSessionDois(",
            "api.adjudicateApply(",
        ):
            self.assertIn(token, self.discover, token)

    def test_api_module_exposes_the_session_surface(self) -> None:
        for token in (
            '"/api/discover/sessions/latest"',
            "/api/discover/sessions/${encodeURIComponent(sessionId)}/rows",
            "/api/discover/sessions/${encodeURIComponent(sessionId)}/resume",
            "/api/discover/sessions/${encodeURIComponent(sessionId)}/export-dois",
            '"/api/discover/adjudicate/apply"',
        ):
            self.assertIn(token, self.api, token)

    def test_types_carry_the_session_shapes(self) -> None:
        for token in (
            "export interface DiscoverySessionSummary",
            "export interface SessionSelection",
            "export interface SessionQueueHandoff",
            "export interface DiscoverSessionRowsPayload",
            "export interface AdjudicateApplyPayload",
        ):
            self.assertIn(token, self.types, token)

    def test_adjudicate_prepare_sends_only_a_session_id(self) -> None:
        """零 413 的核心：会话态的 prepare 请求体里不能再有 records。"""
        block = self.discover.split("const startAdjudication = useCallback(", 1)[1]
        block = block.split("setAdjudicateBusy(true);", 1)[0]
        self.assertIn("body = { session_id: sessionId };", block)
        self.assertIn("records: pending,", block, "本地态的兼容通道必须原样保留")

    def test_paging_constants_are_the_documented_ones(self) -> None:
        self.assertIn("const SESSION_PAGE_SIZE = 500;", self.discover)
        self.assertIn("const SESSION_REJECTED_PAGE = 1000;", self.discover)

    def test_queue_hands_off_a_lightweight_payload(self) -> None:
        block = self.discover.split("const queue = useCallback(", 1)[1]
        block = block.split("\n  }, [", 1)[0]
        self.assertIn("onQueueSession?.({", block)
        self.assertIn("session_id: sessionId,", block)
        self.assertIn("selection,", block)
        self.assertIn("totalCount: selectedCount,", block)
        self.assertIn("previewRows,", block)


class SessionQueueWiringTests(Wave34FrontendBase):
    def test_app_holds_a_session_queue_next_to_the_manual_one(self) -> None:
        for token in (
            "const [sessionQueue, setSessionQueue] = useState<SessionQueueHandoff | null>(null);",
            "const queuedCount = sessionQueue ? sessionQueue.totalCount : queue.length;",
            "const removeSessionRow = useCallback(",
            "const appendSessionPreview = useCallback(",
            "const clearQueues = useCallback(",
            "onQueueSession={(handoff) => {",
        ):
            self.assertIn(token, self.app, token)

    def test_removing_a_session_row_edits_the_selection_not_an_array(self) -> None:
        block = self.app.split("const removeSessionRow = useCallback(", 1)[1]
        block = block.split("\n  }, []);", 1)[0]
        for token in (
            'mode === "include_row_ids"',
            'mode = "exclude_row_ids"',
            "totalCount = Math.max(0, current.totalCount - 1)",
            "previewRows: current.previewRows.filter(",
        ):
            self.assertIn(token, block, token)

    def test_acquire_starts_stage2_by_session_id(self) -> None:
        block = self.acquire.split("const start = useCallback(", 1)[1]
        block = block.split("\n  }, [", 1)[0]
        self.assertIn("session_id: sessionQueue.session_id,", block)
        self.assertIn("selection: sessionQueue.selection,", block)
        self.assertIn("records: queue,", block, "手动队列的兼容通道必须原样保留")

    def test_acquire_exports_dois_through_the_server(self) -> None:
        self.assertIn("api.exportSessionDois(", self.acquire)

    def test_acquire_pages_the_preview_on_demand(self) -> None:
        self.assertIn("api.discoverSessionRows(", self.acquire)
        self.assertIn("const SessionQueuePreviewCard = memo(", self.acquire)
        self.assertIn('status: "confirmed",', self.acquire)
        self.assertIn("only_with_doi: true,", self.acquire)

    def test_the_manual_queue_card_is_untouched(self) -> None:
        """手动队列的每一个字面契约都被旧测试钉死，Wave 34 不许顺手改它。"""
        for token in (
            "const QueuePreviewCard = memo(function QueuePreviewCard({",
            "() => queue.map((record, index) => ({ record, index }))",
            't("待下载队列（{n} 条）", { n: queue.length })',
            "onClick={() => onRemoveQueued(index)}",
            'data-testid="download-queue"',
            'queue.length ? " accent" : ""',
            "清空队列",
            "queue-remove",
        ):
            self.assertIn(token, self.acquire, token)


class I18nAndStyleTests(unittest.TestCase):
    def test_every_cjk_key_has_an_english_entry_and_no_duplicates(self) -> None:
        cjk = re.compile(r"[\u4e00-\u9fff]")
        used: set[str] = set()
        pattern = re.compile(r"""\bt\(\s*"((?:[^"\\]|\\.)*)"\s*[,)]""")
        for base, dirs, names in os.walk(UI):
            dirs[:] = [item for item in dirs if item != "node_modules"]
            for name in names:
                if not name.endswith((".tsx", ".ts")) or name == "en.ts":
                    continue
                for match in pattern.finditer(_read(Path(base) / name)):
                    if cjk.search(match.group(1)):
                        used.add(match.group(1))
        source = _read(UI / "src" / "i18n" / "en.ts")
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', source, re.MULTILINE)
        missing = sorted(key for key in used if key not in set(keys))
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(missing, [], "新增中文文案必须同步进 en.ts")
        self.assertEqual(duplicates, [], "en.ts 里不许出现重复键")

    def test_every_stylesheet_stays_under_its_ceiling(self) -> None:
        for path in sorted((UI / "src" / "styles").glob("*.css")):
            lines = len(_read(path).splitlines())
            ceiling = 500 if path.name == "fluent.css" else 700
            self.assertLess(lines, ceiling, "%s 有 %d 行" % (path.name, lines))

    def test_no_personal_paths_or_secrets_leaked_into_the_front_end(self) -> None:
        """只查"看起来像真的"的形态：盘符绝对路径、赋值给变量的密钥、sk- 前缀串。

        两处必须放行，否则这条断言只会逼着人删提示语：
        * ``en.ts`` 是文案字典，里面 ``F:\\\\Papers\\\\ref.pdf`` 是**给用户看的示例**，
          不是本机路径；
        * 只搜 ``secret`` 这个词会命中「名称里含 token / key / secret 会被拒绝」
          这类说明文案。"""
        drive = re.compile(r"[A-Za-z]:\\\\")
        secret = re.compile(
            r"""(?ix)
            (?: \b (?: api[_-]?key | secret | token | password ) \b \s* [:=] \s*
                ["'] [A-Za-z0-9_\-]{12,} ["'] )
            | (?: \bsk- [A-Za-z0-9_\-]{16,} )
            | (?: \bbearer \s+ [A-Za-z0-9_\-.]{16,} )
            """)
        for base, dirs, names in os.walk(UI / "src"):
            dirs[:] = [item for item in dirs if item != "node_modules"]
            for name in names:
                if not name.endswith((".tsx", ".ts", ".css")):
                    continue
                body = _read(Path(base) / name)
                self.assertIsNone(secret.search(body), "%s 里有疑似密钥" % name)
                if name == "en.ts":
                    continue
                self.assertIsNone(drive.search(body), "%s 里有盘符绝对路径" % name)


# --------------------------------------------------------------------------- #
# 2. 真实 aiohttp 全链路大尺度集成
# --------------------------------------------------------------------------- #


class FakeExecutor:
    """假的 Stage-2：只建一个 job、更新状态，不碰网络也不碰文件。"""

    def __init__(self) -> None:
        self.calls: list = []

    def __call__(self, db, paths, config, library_id, records, **kwargs):
        job_id = db.create_job(library_id, "pipeline")
        records = list(records)
        self.calls.append({"library_id": library_id, "records": records,
                           "job_id": job_id})
        counts = {"total": len(records), "archived_new": len(records),
                  "failed": 0, "remaining": 0}
        items = [{"doi": item.doi, "title": item.title, "status": "archived_new"}
                 for item in records]
        db.update_job_state(job_id, "DONE", stage="COMPLETED")
        return PipelineResult(ok=True, mode="two-stage", stage="COMPLETED",
                              library_id=library_id, job_id=job_id,
                              counts=counts, items=items)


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

    async def await_task(self, task_id: str, timeout: float = 600.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            snapshot = self.runner.snapshot(task_id)
            if snapshot is not None and snapshot["state"] in TERMINAL:
                return snapshot
            await asyncio.sleep(0.05)
        self.fail("task %s did not settle" % task_id)

    async def run_batch(self, payload: dict) -> dict:
        status, body = await self.post("/api/discover/start", payload)
        self.assertEqual(status, 202, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["session_id"].startswith("ds-"))
        task = await self.await_task(body["task_id"])
        self.assertEqual(task["state"], "done", task.get("message"))
        return task["result"]

    def register_library(self, library_id: str = "lib-a") -> None:
        database = Database(self.root)
        try:
            database.register_library(library_id, "A", str(self.library_dir))
        finally:
            database.close()

    async def await_pipeline(self, timeout: float = 120.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.manager.state not in ("RUNNING", "STOPPING"):
                return
            await asyncio.sleep(0.05)
        self.fail("stage-2 did not settle")

    def make_batch_files(self) -> list[str]:
        """220 份文件：80 份纯 DOI（每份 20 条）+ 140 份裸引文（每份 10 条）。

        两类文件必须分开——文本解析器对"整份都是 DOI"走批量通道，混进裸引文就
        退化成一条记录（Wave 34 之前没人踩过这个组合，因为上限只有 50）。
        """
        paths: list[str] = []
        serial = 0
        for index in range(DOI_FILES):
            path = self.work / ("doi%03d.txt" % index)
            lines = []
            for _ in range(DOIS_PER_FILE):
                lines.append("10.3400/w34-%05d" % serial)
                serial += 1
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            paths.append(str(path))
        serial = 0
        for index in range(RAW_FILES):
            path = self.work / ("raw%03d.txt" % index)
            blocks = []
            for _ in range(RAW_PER_FILE):
                blocks.append(
                    "Author%d W. Wave34 pending paper %05d. "
                    "Journal of Wave34, %d, %d(%d):%d-%d."
                    % (serial, serial, 2000 + serial % 20, 1 + serial % 9,
                       serial % 4 + 1, serial * 3 + 1, serial * 3 + 9))
                serial += 1
            path.write_text("\n\n".join(blocks) + "\n", encoding="utf-8")
            paths.append(str(path))
        self.assertEqual(len(paths), BATCH_FILES)
        return paths


class Wave34FullChainTests(_ServerCase):
    """一次跑完整条链：发现 → 落盘 → 刷新恢复 → 分页 → 裁决 → Stage-2 → 导出。"""

    async def test_two_hundred_and_twenty_files_three_thousand_rows_zero_413(self) -> None:
        self.register_library()
        paths = self.make_batch_files()

        # ---- 1. 220 份文件批量发现（旧上限 50 会直接 400） --------------------
        result = await self.run_batch({"file_paths": paths, "offline": True,
                                       "use_grobid": False})
        session_id = result["session_id"]
        self.assertEqual(result["file_count"], BATCH_FILES)
        self.assertEqual(result["completed_files"], BATCH_FILES)
        self.assertEqual(result["total_records"], RECORD_TOTAL)
        self.assertEqual(result["counts"]["total"], RECORD_TOTAL)
        self.assertEqual(result["counts"]["confirmed"], CONFIRMED_TOTAL)
        self.assertEqual(result["counts"]["review"], REVIEW_TOTAL)
        self.assertTrue(result["records_truncated"],
                        "3,000 条远超内联上限，任务结果必须截断并报总数")
        self.assertLessEqual(len(result["records"]), 500)

        # ---- 2. 刷新恢复：会话在 sessions.sqlite3 里，不在浏览器内存里 ---------
        status, latest = await self.get("/api/discover/sessions/latest")
        self.assertEqual(status, 200)
        self.assertTrue(latest["found"])
        session = latest["session"]
        self.assertEqual(session["session_id"], session_id)
        self.assertEqual(session["counts"]["total"], RECORD_TOTAL)
        self.assertEqual(session["pending_files"], 0)
        self.assertTrue((self.paths.root / "staging_discovery").is_dir())

        # ---- 3. 分页拉取：服务端筛选 + 稳定排序 -------------------------------
        status, first = await self.get(
            "/api/discover/sessions/%s/rows?limit=500" % session_id)
        self.assertEqual(status, 200)
        self.assertEqual(first["total"], RECORD_TOTAL)
        self.assertEqual(len(first["rows"]), 500)
        self.assertEqual(first["rows"][0]["row_id"], "r0001")

        status, second = await self.get(
            "/api/discover/sessions/%s/rows?limit=500&offset=500" % session_id)
        self.assertEqual(status, 200)
        self.assertEqual(second["rows"][0]["row_id"], "r0501")
        self.assertNotEqual(first["rows"][0]["row_id"], second["rows"][0]["row_id"])

        status, exportable = await self.get(
            "/api/discover/sessions/%s/rows?status=confirmed&only_with_doi=1&limit=1"
            % session_id)
        self.assertEqual(status, 200)
        self.assertEqual(exportable["total"], CONFIRMED_TOTAL,
                         "「全部已确认」的精确条数由服务端给，前端不自己数")

        # ---- 4. 零 413 的裁决准备：请求体只有一个 session_id ------------------
        status, review_page = await self.get(
            "/api/discover/sessions/%s/rows?status=review&limit=1" % session_id)
        self.assertEqual(status, 200)
        decide_row = review_page["rows"][0]["row_id"]
        status, patched = await self.patch(
            "/api/discover/sessions/%s/rows/%s" % (session_id, decide_row),
            {"candidates": [{"doi": "10.3400/w34-cand",
                             "title": "Wave34 pending paper 00000",
                             "authors": ["Author0 W"], "year": 2021}]})
        self.assertEqual(status, 200, patched)

        prepare_body = {"session_id": session_id, "enrich_abstracts": False}
        self.assertLess(len(json.dumps(prepare_body).encode("utf-8")), 1024,
                        "零 413 的关键：请求体里不再有整批记录")
        status, prepared = await self.post("/api/discover/adjudicate/prepare",
                                           prepare_body)
        self.assertEqual(status, 200, prepared)
        self.assertEqual(prepared["session_id"], session_id)
        self.assertEqual(prepared["total"], 100, "单批上限 MAX_BATCH_ITEMS")
        self.assertEqual(prepared["decide_count"], 1)
        self.assertEqual(prepared["remaining"], REVIEW_TOTAL - 100)

        # ---- 5. Agent 提交 + 服务端原子写回 ----------------------------------
        request = json.loads(
            adjudication.request_path(self.root).read_text(encoding="utf-8"))
        batch_id = request["batch_id"]
        decisions = []
        for item in request["items"]:
            if item["mode"] == "decide":
                decisions.append({"row_id": item["row_id"],
                                  "doi": "10.3400/w34-cand",
                                  "reason": "候选元数据一致"})
            else:
                # Class B 没有候选：给不出 DOI 就是「拒绝」，这同样是一条正式结论，
                # 而且**不联网**——Class B 一旦带 DOI 就要去注册机构核验。
                decisions.append({"row_id": item["row_id"],
                                  "reason": "模型认为没有同一著作的候选"})
        status, submitted = await self.post("/api/discover/adjudicate/submit",
                                            {"batch_id": batch_id,
                                             "decisions": decisions})
        self.assertEqual(status, 200, submitted)
        self.assertEqual(submitted["summary"]["confirmed"], 1)
        self.assertEqual(submitted["summary"]["rejected"], 99)

        status, applied = await self.post("/api/discover/adjudicate/apply",
                                          {"session_id": session_id,
                                           "batch_id": batch_id})
        self.assertEqual(status, 200, applied)
        self.assertTrue(applied["found"])
        self.assertEqual(applied["applied"], 100)
        self.assertEqual(applied["confirmed"], 1)
        self.assertEqual(applied["rejected"], 99)
        self.assertEqual(applied["counts"]["confirmed"], CONFIRMED_TOTAL + 1)
        self.assertEqual(applied["counts"]["review"], REVIEW_TOTAL - 1)

        # 游标真的前进了：这一批 100 行**全部**记了 verdict（confirmed 1 + rejected 99），
        # 所以待裁决池是 1,400 → 1,300，再切一批 100 之后还剩 1,200。
        # 只按「确认了几条」去减会得到 1,299——那正是"被拒的行被无限重发"的老毛病。
        status, again = await self.post("/api/discover/adjudicate/prepare",
                                        prepare_body)
        self.assertEqual(status, 200)
        self.assertEqual(again["total"], 100)
        self.assertEqual(again["remaining"], REVIEW_TOTAL - 100 - 100)

        # ---- 6. 零 413 的 Stage-2 启动：1,601 条确认记录 ---------------------
        start_body = {"library_id": "lib-a", "session_id": session_id,
                      "selection": {"mode": "all_confirmed"},
                      "allow_network": False}
        self.assertLess(len(json.dumps(start_body).encode("utf-8")), 1024,
                        "1,601 条记录如果走旧通道，请求体会是几 MB")
        status, started = await self.post("/api/pipeline/start", start_body)
        self.assertEqual(status, 202, started)
        self.assertEqual(started["total"], CONFIRMED_TOTAL + 1)
        await self.await_pipeline()
        self.assertEqual(len(self.executor.calls[-1]["records"]),
                         CONFIRMED_TOTAL + 1)

        # ---- 7. 导出完整去重 DOI 列表 ----------------------------------------
        status, exported = await self.post(
            "/api/discover/sessions/%s/export-dois" % session_id,
            {"selection": {"mode": "all_confirmed"}})
        self.assertEqual(status, 200)
        self.assertEqual(exported["count"], CONFIRMED_TOTAL + 1)
        self.assertEqual(len(set(exported["dois"])), len(exported["dois"]),
                         "导出的 DOI 必须去重")
        self.assertIn("10.3400/w34-cand", exported["dois"])
        self.assertIn("10.3400/w34-00000", exported["dois"])

    async def test_a_refresh_in_the_middle_still_finds_everything(self) -> None:
        """单独再钉一次"刷新不丢结果"：只查 latest + 分页，不依赖任务结果。"""
        result = await self.run_batch({
            "file_paths": self.make_batch_files(), "offline": True,
            "use_grobid": False})
        session_id = result["session_id"]

        status, latest = await self.get("/api/discover/sessions/latest")
        self.assertEqual(status, 200)
        self.assertTrue(latest["found"])
        self.assertEqual(latest["session"]["counts"]["total"], RECORD_TOTAL)

        collected: list[str] = []
        offset = 0
        while True:
            status, page = await self.get(
                "/api/discover/sessions/%s/rows?limit=1000&offset=%d"
                % (session_id, offset))
            self.assertEqual(status, 200)
            if not page["rows"]:
                break
            collected.extend(row["row_id"] for row in page["rows"])
            offset += len(page["rows"])
            if offset >= page["total"]:
                break
        self.assertEqual(len(collected), RECORD_TOTAL)
        self.assertEqual(len(set(collected)), RECORD_TOTAL, "分页不许重行或漏行")

    async def test_the_session_database_is_not_the_main_database(self) -> None:
        result = await self.run_batch({
            "file_paths": self.make_batch_files()[:2], "offline": True,
            "use_grobid": False})
        staging = self.paths.root / "staging_discovery"
        self.assertTrue(any(staging.glob("*.sqlite3")),
                        "会话库必须落在 staging_discovery 下")
        self.assertFalse((self.paths.root / "data" / "sessions.sqlite3").exists(),
                         "会话库绝不能是主库")
        self.assertTrue(result["session_id"].startswith("ds-"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
