"""V4.3.0 Wave 38A：知网可见 DOM 误报根治 + Stage-2 稳定性。

这一波修的四个 Bug 有一个共同点：**它们都不是"功能没写"，而是"在真实规模下
判据错了"**。所以这里的测试也围绕判据写，而不是围绕函数签名写：

1. **Bug #1（知网误报）**：正常检索结果页因为模板里藏着一个 ``display:none`` 的
   "安全验证"弹窗被判成 ``CAPTCHA_REQUIRED``。判据从"扫全文"改成"结果优先"——
   可见内容在、可见遮罩不在，就放行；可见遮罩在，就严格报验证码/登录。
2. **Bug #2A（配额）**：``temp/`` 默认 100 MiB 装不下真实批次；失败/校验拒绝的
   ``.part`` 不删、待核实文件混在配额里被当垃圾清掉。
3. **Bug #2B（暂停与断点）**：配额撞顶把作业打成 ERROR、SQLite 里永远 RUNNING、
   界面"无条目"；重启后不知道"还剩哪些"。
4. **Bug #2C（源熔断）**：被 429 的源在整批里被反复敲门。

全程离线：CDP 用假会话，HTTP 用注入的桩，时钟全部注入，没有一次真实等待。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp import ClientSession  # noqa: E402

from litman.acquisition.cdp_client import CdpTarget  # noqa: E402
from litman.acquisition.cnki_cdp import (  # noqa: E402
    BLOCK_CAPTCHA,
    BLOCK_LOGIN,
    CnkiError,
    JS_BODY_TEXT,
    JS_EXTRACT_SEARCH_RESULTS,
    JS_PAGE_DIAGNOSTIC,
    JS_SEARCH_ROWS,
    capture_cnki_tab,
    cnki_item_to_bib_record,
    detect_cnki_block_signal,
)
from litman.acquisition.source_health import (  # noqa: E402
    SourceHealthTracker,
)
from litman.acquisition.sources import (  # noqa: E402
    SourceChain,
    SourceResult,
)
from litman.acquisition.temp_workspace import (  # noqa: E402
    REVIEW_HOLD_DIRNAME,
    TempBudgetExceeded,
    TempWorkspace,
)
from litman.db import Database  # noqa: E402
from litman.discovery.bib_record import BibRecord  # noqa: E402
from litman.pipeline.checkpoint import (  # noqa: E402
    CHECKPOINT_FILENAME,
    PipelineCheckpointStore,
)
from litman.pipeline.orchestrator import (  # noqa: E402
    PipelineResult,
    _note_cooldown_skips,
    _settle_downloaded,
    execute_bib_records,
)
from litman.portable import (  # noqa: E402
    DEFAULT_TEMP_MAX_BYTES,
    TEMP_MAX_MB_MAX,
    TEMP_MAX_MB_MIN,
    PortableConfig,
    PortableError,
    init_portable_root,
    normalize_temp_max_mb,
    save_config,
    temp_max_mb,
)
from litman.server.app import start_server  # noqa: E402
from litman.server.pipeline_manager import PipelineManager  # noqa: E402

TOKEN_HEADER = "X-Litman-Token"
MB = 1024 * 1024

TITLE = "深度学习在教学设计中的应用研究"
AUTHOR = "张三"
RESULT_URL = "https://kns.cnki.net/kns8s/defaultresult/index?kw=%E6%B7%B1%E5%BA%A6"
DETAIL_URL = ("https://kns.cnki.net/kcms/detail/detail.aspx"
              "?dbcode=CDFD&dbname=CDFD2023&filename=1023123456.nh")


# --------------------------------------------------------------------------- #
# 1. 知网：判据（纯函数）
# --------------------------------------------------------------------------- #
class CnkiVisibilitySignalTests(unittest.TestCase):
    """Bug #1 的判据层：结果优先，可见遮罩其次。"""

    def test_a_hidden_captcha_popup_no_longer_blocks_a_result_page(self):
        # 实测现场：正常结果页 + 模板里一个 display:none 的"安全验证"层。
        # 旧版扫全文 → CAPTCHA_REQUIRED，整批停摆。
        self.assertIsNone(detect_cnki_block_signal(
            RESULT_URL, "中国知网-检索结果",
            "高级检索 出版物检索 登录 注册 安全验证 请拖动滑块完成验证",
            has_result_rows=True, has_visible_overlay=False))

    def test_a_detail_page_with_visible_content_also_passes(self):
        self.assertIsNone(detect_cnki_block_signal(
            DETAIL_URL, "深度学习在教学设计中的应用研究-知网",
            "登录 安全验证 摘要 下载", has_result_rows=False,
            has_detail_content=True, has_visible_overlay=False))

    def test_a_visible_captcha_overlay_always_wins(self):
        reason, detail = detect_cnki_block_signal(
            RESULT_URL, "中国知网-检索结果", "高级检索 登录",
            has_result_rows=True, has_visible_overlay=True,
            overlay_kind="captcha", overlay_text="安全验证 请拖动滑块")
        self.assertEqual(reason, BLOCK_CAPTCHA)
        self.assertIn("滑块", detail)

    def test_a_visible_login_overlay_is_a_login_wall(self):
        reason, _detail = detect_cnki_block_signal(
            RESULT_URL, "中国知网", "", has_result_rows=True,
            has_visible_overlay=True, overlay_kind="login",
            overlay_text="机构登录 / CARSI 校外访问")
        self.assertEqual(reason, BLOCK_LOGIN)

    def test_an_unclassified_overlay_falls_back_to_its_own_text(self):
        # 常见形态：一个可见的 layui 层，种类没认出来，但文字是验证码。
        self.assertEqual(detect_cnki_block_signal(
            RESULT_URL, "", "登录", has_visible_overlay=True,
            overlay_kind="other", overlay_text="请拖动滑块完成验证")[0], BLOCK_CAPTCHA)

    def test_an_advert_overlay_over_real_results_is_not_a_block(self):
        # 可见的广告弹层不带验证码/登录证据：有可见结果就不该拦。
        self.assertIsNone(detect_cnki_block_signal(
            RESULT_URL, "中国知网-检索结果", "高级检索 出版物检索 登录",
            has_result_rows=True, has_visible_overlay=True,
            overlay_kind="other", overlay_text="限时活动 立即查看"))

    def test_without_any_visible_content_the_old_scan_still_applies(self):
        # 没有任何可见内容、也没有可见遮罩：不能因为"结果标记为假"就放行，
        # 否则一个真的验证码页（DOM 全空）会被当成正常页。
        self.assertEqual(detect_cnki_block_signal(
            "https://kns.cnki.net/verify/x", "", "安全验证：请拖动滑块")[0],
            BLOCK_CAPTCHA)

    def test_the_legacy_three_argument_call_is_unchanged(self):
        # Wave 37A 的单测全部按三参数调用：签名向后兼容是硬要求。
        self.assertEqual(detect_cnki_block_signal(
            "https://kns.cnki.net/x", "安全验证", "请登录后拖动滑块完成验证")[0],
            BLOCK_CAPTCHA)
        self.assertIsNone(detect_cnki_block_signal(
            "https://kns.cnki.net/kns8s/defaultresult/index?kw=x",
            "中国知网-检索结果", "高级检索 出版物检索 登录 注册 我的图书馆"))


class CnkiScriptContractTests(unittest.TestCase):
    """脚本形态的契约：这几条决定了"误报"会不会回来。"""

    def test_visible_text_never_falls_back_to_text_content(self):
        # ``textContent`` 会把隐藏节点里的字一起收进来——那正是误报的源头。
        self.assertNotIn("textContent", JS_BODY_TEXT)
        self.assertIn("createTreeWalker", JS_BODY_TEXT)
        self.assertIn("getComputedStyle", JS_BODY_TEXT)

    def test_the_fix_knows_fixed_and_sticky_overlays(self):
        # fixed/sticky 的 offsetParent 天然是 null，用它判隐藏会放过真验证码。
        for script in (JS_BODY_TEXT, JS_PAGE_DIAGNOSTIC):
            self.assertNotIn("offsetParent", script)
            self.assertIn("getBoundingClientRect", script)

    def test_the_diagnostic_reports_the_three_visibility_signals(self):
        for key in ("has_result_rows", "has_detail_content",
                    "has_visible_overlay", "overlay_kind", "overlay_text"):
            self.assertIn(key, JS_PAGE_DIAGNOSTIC)
        self.assertIn("opacity", JS_PAGE_DIAGNOSTIC)
        self.assertIn('input[type="password"]', JS_PAGE_DIAGNOSTIC)

    def test_search_extraction_covers_the_kns_table_columns(self):
        for selector in ("td.name a.fz14", "td.author", "td.source",
                         "td.date", "td.data"):
            self.assertIn(selector, JS_SEARCH_ROWS)
        self.assertIs(JS_EXTRACT_SEARCH_RESULTS, JS_SEARCH_ROWS)


class CnkiDatabaseColumnTests(unittest.TestCase):
    def test_the_database_column_tells_the_doc_type(self):
        record = cnki_item_to_bib_record({
            "title": TITLE, "authors": AUTHOR, "year": "2023",
            "url": DETAIL_URL, "database": "中国博士学位论文全文数据库",
            "source": "北京师范大学"})
        self.assertEqual(record.doc_type, "THESIS")
        self.assertEqual(record.degree, "博士")

    def test_an_unknown_database_column_does_not_guess(self):
        record = cnki_item_to_bib_record({
            "title": TITLE, "authors": AUTHOR, "year": "2023", "database": "其他"})
        self.assertEqual(record.doc_type, "")


# --------------------------------------------------------------------------- #
# 2. 知网：整条抓取链（假 CDP 会话）
# --------------------------------------------------------------------------- #
class _FakeSession:
    """只回答本模块真正会问的那几个问题，页面内容由 ``diag`` 决定。"""

    def __init__(self, diag: dict, rows: list | None = None) -> None:
        self.diag = diag
        self.rows = list(rows or [])
        self.expressions: list = []

    async def eval_js(self, expression, await_promise=False):
        text = str(expression or "")
        self.expressions.append(text)
        if "LM_CNKI_DIAG" in text:
            return dict(self.diag)
        if "LM_CNKI_ROWS" in text:
            return list(self.rows)
        if "LM_CNKI_PAGENO" in text:
            return "1"
        if "LM_CNKI_BODY" in text:
            return self.diag.get("visible_text", "")
        if "location.href" in text:
            return self.diag.get("url", "")
        if "document.title" in text:
            return self.diag.get("title", "")
        return None


class _FakeClient:
    def __init__(self, session) -> None:
        self.session = session
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        self.closed = True
        return False

    async def list_targets(self):
        return [CdpTarget("PAGE-1", "page", "中国知网-检索结果", RESULT_URL,
                          "ws://127.0.0.1:9333/devtools/page/PAGE-1")]

    async def connect_tab(self, _target):
        return self.session


class CnkiCaptureFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "Portable Root"
        self.root.mkdir()
        init_portable_root(self.root)
        save_config(init_portable_root(self.root), PortableConfig())

    async def asyncTearDown(self) -> None:
        await asyncio.sleep(0)
        self._tmp.cleanup()

    async def _capture(self, diag, rows=None):
        session = _FakeSession(diag, rows)
        client = _FakeClient(session)
        result = await capture_cnki_tab(
            self.root, config=PortableConfig(), max_pages=1,
            cdp_factory=lambda _port: client,
            sleep_fn=lambda _seconds: asyncio.sleep(0))
        return result, session, client

    async def test_a_result_page_with_hidden_captcha_text_is_captured(self):
        diag = {"url": RESULT_URL, "title": "中国知网-检索结果",
                "visible_text": "高级检索 出版物检索 登录 安全验证",
                "has_result_rows": True, "result_row_count": 2,
                "has_detail_content": False, "has_visible_overlay": False}
        rows = [{"title": TITLE, "authors": AUTHOR, "source": "北京师范大学",
                 "year": "2023", "dbcode": "CDFD", "filename": "1023123456.nh",
                 "url": DETAIL_URL}]
        result, session, client = await self._capture(diag, rows)
        self.assertEqual(len(result["records"]), 1, "正常列表页必须抓得下来")
        self.assertEqual(result["records"][0].title, TITLE)
        self.assertTrue(client.closed, "CDP 连接必须被显式关掉")

    async def test_a_real_visible_overlay_stops_with_need_human(self):
        diag = {"url": RESULT_URL, "title": "中国知网",
                "visible_text": "安全验证 请拖动滑块完成验证",
                "has_result_rows": True, "result_row_count": 3,
                "has_detail_content": False, "has_visible_overlay": True,
                "overlay_kind": "captcha", "overlay_text": "安全验证 请拖动滑块"}
        with self.assertRaises(CnkiError) as caught:
            await self._capture(diag, [])
        self.assertEqual(caught.exception.code, "E_CNKI_NEED_HUMAN")
        self.assertEqual(caught.exception.pause_reason, BLOCK_CAPTCHA)


# --------------------------------------------------------------------------- #
# 3. temp 配额：默认值、读取兼容、写入校验
# --------------------------------------------------------------------------- #
class TempQuotaConfigTests(unittest.TestCase):
    def test_the_default_is_one_gib_and_the_range_is_explicit(self):
        self.assertEqual(DEFAULT_TEMP_MAX_BYTES, 1024 * MB)
        self.assertEqual(PortableConfig().temp_max_bytes, 1024 * MB)
        self.assertEqual((TEMP_MAX_MB_MIN, TEMP_MAX_MB_MAX), (64, 65536))
        self.assertEqual(temp_max_mb(PortableConfig()), 1024)

    def test_an_old_settings_file_keeps_its_own_quota(self):
        # 旧文件写着 100 MiB：合法，原样生效，不被"新默认值"悄悄改掉。
        config = PortableConfig.from_dict({"temp_max_bytes": 100 * MB})
        self.assertEqual(config.temp_max_bytes, 100 * MB)
        # 缺键才是新默认值。
        self.assertEqual(PortableConfig.from_dict({}).temp_max_bytes, 1024 * MB)
        # 手改坏的数字不该让程序起不来：退回默认。
        self.assertEqual(PortableConfig.from_dict({"temp_max_bytes": "abc"})
                         .temp_max_bytes, 1024 * MB)

    def test_the_legal_range_is_enforced_at_the_write_boundary(self):
        self.assertEqual(normalize_temp_max_mb(64), 64 * MB)
        self.assertEqual(normalize_temp_max_mb(65536), 65536 * MB)
        for bad in (63, 65537, 0, -1, True, None, "x", 1.5):
            with self.assertRaises(PortableError) as caught:
                normalize_temp_max_mb(bad)
            self.assertEqual(caught.exception.code, "E_CONFIG_TEMP_MAX", bad)


class _FakeDownloader:
    def __init__(self, workspace=None) -> None:
        self.workspace = workspace


class TempWorkspaceReviewHoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "portable"
        self.paths = init_portable_root(self.root)
        self.workspace = TempWorkspace(self.paths, replace(PortableConfig(),
                                                           temp_max_bytes=1024 * MB))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _slot_with_bytes(self, size: int = 32) -> object:
        slot = self.workspace.allocate(job_id=1, item_id=1, source="openalex")
        slot.path.write_bytes(b"x" * size)
        self.workspace.release(slot)
        return slot

    def test_a_review_file_moves_out_of_the_quota(self):
        slot = self._slot_with_bytes(4096)
        self.assertGreater(self.workspace.usage(), 0)
        held = self.workspace.hold_for_review(slot.path)
        self.assertIsNotNone(held)
        self.assertEqual(held.parent.name, REVIEW_HOLD_DIRNAME)
        self.assertTrue(held.is_file())
        self.assertFalse(slot.path.exists(), "移走之后原位不该还留一份")
        self.assertEqual(self.workspace.usage(), 0, "待核实区不计入下载配额")
        status = self.workspace.status()
        self.assertEqual(status["review_hold_count"], 1)
        self.assertEqual(status["review_hold_bytes"], 4096)
        self.assertEqual(status["usage_bytes"], 0)

    def test_the_held_file_is_not_removed_by_budget_cleanup(self):
        slot = self._slot_with_bytes(4096)
        held = self.workspace.hold_for_review(slot.path)
        # 配额压到 1 字节：正常清理会删掉所有空闲槽位，但待核实文件必须活下来。
        self.workspace.config = replace(self.workspace.config, temp_max_bytes=1)
        try:
            self.workspace.clean()
        except TempBudgetExceeded:  # pragma: no cover - clean 不抛
            self.fail("clean() 不该抛 TempBudgetExceeded")
        self.assertTrue(held.is_file(), "待核实现场不能被当成垃圾清掉")

    def test_discard_file_deletes_part_and_meta_only_inside_the_workspace(self):
        slot = self._slot_with_bytes(16)
        self.assertTrue(self.workspace.discard_file(slot.path))
        self.assertFalse(slot.path.exists())
        self.assertFalse(slot.meta_path.exists())

        outside = Path(self._tmp.name) / "do-not-touch.pdf"
        outside.write_bytes(b"%PDF-1.7\n")
        self.assertFalse(self.workspace.discard_file(outside),
                         "工作区之外的文件一律不碰")
        self.assertTrue(outside.is_file())

    def test_settle_downloaded_routes_keep_versus_delete(self):
        downloader = _FakeDownloader(self.workspace)
        kept = self._slot_with_bytes(8)
        moved = _settle_downloaded(downloader, kept.path, keep=True)
        self.assertIn(REVIEW_HOLD_DIRNAME, moved)
        self.assertTrue(Path(moved).is_file())

        dropped = self._slot_with_bytes(8)
        returned = _settle_downloaded(downloader, dropped.path, keep=False)
        self.assertEqual(returned, str(dropped.path))
        self.assertFalse(dropped.path.exists(), "校验拒绝的 .part 必须当场删掉")

    def test_settle_downloaded_without_a_workspace_is_a_no_op(self):
        stray = Path(self._tmp.name) / "stray.part"
        stray.write_bytes(b"x")
        self.assertEqual(_settle_downloaded(_FakeDownloader(None), stray, keep=False),
                         str(stray))
        self.assertTrue(stray.is_file(), "拿不到工作区时绝不自己猜路径删文件")


# --------------------------------------------------------------------------- #
# 4. 设置接口：temp_max_mb 的读写与拒绝
# --------------------------------------------------------------------------- #
class _HttpCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        web_dir = base / "web"
        web_dir.mkdir()
        (web_dir / "index.html").write_text("<!doctype html><html></html>",
                                            encoding="utf-8")
        self.config = PortableConfig()
        init_portable_root(self.root)
        save_config(init_portable_root(self.root), self.config)
        self.handle = await start_server(self.root, web_dir)
        self.base_url = "http://127.0.0.1:%d" % self.handle.port
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    def headers(self) -> dict:
        return {TOKEN_HEADER: self.handle.token}

    async def get_json(self, path: str):
        async with self.session.get(self.base_url + path,
                                    headers=self.headers()) as response:
            return response.status, await response.json()

    async def patch_json(self, path: str, payload: dict):
        async with self.session.patch(self.base_url + path, json=payload,
                                      headers=self.headers()) as response:
            return response.status, await response.json()

    def saved_settings(self) -> dict:
        return json.loads((Path(self.root) / "config" / "settings.json")
                          .read_text(encoding="utf-8"))


class TempQuotaRouteTests(_HttpCase):
    async def test_the_default_is_served_as_whole_mebibytes(self):
        status, body = await self.get_json("/api/settings/ui")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["settings"]["temp_max_mb"], 1024)
        # ``temp_max_bytes`` 不是界面键（读写都走 ``temp_max_mb``），落盘值由下面的
        # 持久化用例断言。

    async def test_a_legal_update_persists_the_byte_value(self):
        status, body = await self.patch_json("/api/settings/ui", {"temp_max_mb": 2048})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["settings"]["temp_max_mb"], 2048)
        self.assertEqual(self.saved_settings()["temp_max_bytes"], 2048 * MB)

    async def test_out_of_range_is_refused_and_nothing_is_written(self):
        for bad in (63, TEMP_MAX_MB_MAX + 1, 0, True, "x"):
            status, body = await self.patch_json("/api/settings/ui",
                                                 {"temp_max_mb": bad})
            self.assertEqual(status, 400, (bad, body))
            self.assertEqual(body["error"], "E_CONFIG_TEMP_MAX")
        self.assertEqual(self.saved_settings()["temp_max_bytes"], 1024 * MB)

    async def test_the_bounds_themselves_are_accepted(self):
        status, body = await self.patch_json("/api/settings/ui", {"temp_max_mb": 64})
        self.assertEqual(status, 200, body)
        status, body = await self.patch_json("/api/settings/ui",
                                             {"temp_max_mb": TEMP_MAX_MB_MAX})
        self.assertEqual(status, 200, body)


# --------------------------------------------------------------------------- #
# 5. 配额撞顶 → PAUSED（不再是 ERROR，也不再残留 RUNNING）
# --------------------------------------------------------------------------- #
class _StubChain:
    """给一条候选就够了：真正的失败点被安排在下载器上。"""

    has_enabled_last_resort = False

    def __init__(self, url: str) -> None:
        self.url = url

    def collect_candidates(self, doi, **kwargs):
        from litman.acquisition.sources import Candidate

        return [Candidate("stub", self.url, doi=doi, note="oa_pdf")], []


class _BudgetBustingDownloader:
    def __init__(self) -> None:
        self.calls = 0

    def download(self, **_kwargs):
        self.calls += 1
        raise TempBudgetExceeded("workspace would exceed temp_max_bytes=1024",
                                 "raise temp_max_bytes")


class TempBudgetPauseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.library = base / "lib"
        self.library.mkdir()
        self.paths = init_portable_root(self.root)
        self.config = PortableConfig()
        save_config(self.paths, self.config)
        self.db = Database(self.root)
        self.db.register_library("lib-a", "库 A", str(self.library))

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def records(self, count: int = 3) -> list:
        return [BibRecord(title="Paper %d" % index,
                          doi="10.1234/w38a.%d" % index,
                          first_author_family="Doe", year=2020 + index,
                          confirmation_status="confirmed", tier="A")
                for index in range(count)]

    def test_a_budget_exceeded_pauses_instead_of_crashing(self):
        downloader = _BudgetBustingDownloader()
        result = execute_bib_records(
            self.db, self.paths, self.config, "lib-a", self.records(3),
            source_chain=_StubChain("https://example.org/a.pdf"),
            downloader=downloader, allow_network=True)
        self.assertEqual(result.stage, "PAUSED", result.counts)
        self.assertEqual(result.pause_reason, "E_TEMP_BUDGET")
        self.assertEqual(result.counts["remaining"], 3, "一条都没跑完，全部留在剩余里")
        self.assertEqual(result.counts["failed"], 0, "预算不足不是条目的失败")
        with self.db.tx():
            row = self.db._conn.execute(
                "SELECT state, stage, recovery_point FROM jobs WHERE id = ?",
                (result.job_id,)).fetchone()
        self.assertEqual(row["state"], "PAUSED", "jobs 必须是 PAUSED，不能残留 RUNNING")
        self.assertEqual(row["stage"], "PAUSED")
        self.assertEqual(row["recovery_point"], "E_TEMP_BUDGET")

    def test_the_pause_carries_a_readable_detail(self):
        notes: list = []
        execute_bib_records(
            self.db, self.paths, self.config, "lib-a", self.records(1),
            source_chain=_StubChain("https://example.org/a.pdf"),
            downloader=_BudgetBustingDownloader(), allow_network=True,
            on_progress=lambda event: notes.append(event))
        paused = [event for event in notes if event.get("stage") == "PAUSED"]
        self.assertTrue(paused, notes)
        self.assertTrue(any("临时空间" in str(event.get("detail") or "")
                            for event in paused),
                        "暂停时必须给人一句能读懂的原因：%s" % (paused,))


# --------------------------------------------------------------------------- #
# 6. 断点：存储层
# --------------------------------------------------------------------------- #
class CheckpointStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "portable"
        self.store = PipelineCheckpointStore(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def payload(self, **overrides) -> dict:
        data = {"job_id": 7, "library": "lib-a", "total": 3, "completed": 1,
                "remaining": [{"title": "b"}, {"title": "c"}],
                "remaining_count": 2, "state": "PAUSED", "reason": "E_TEMP_BUDGET",
                "started_at": "2026-01-01T00:00:00Z"}
        data.update(overrides)
        return data

    def test_save_load_roundtrip_is_atomic(self):
        path = self.store.save(self.payload())
        self.assertEqual(path.name, CHECKPOINT_FILENAME)
        self.assertFalse(Path(str(path) + ".tmp").exists(), "临时文件必须已被 replace 掉")
        loaded = self.store.load()
        self.assertEqual(loaded["completed"], 1)
        self.assertEqual(len(loaded["remaining"]), 2)
        self.assertEqual(loaded["version"], 1)

    def test_a_corrupt_or_unknown_file_is_simply_absent(self):
        self.assertIsNone(self.store.load())
        self.store.directory.mkdir(parents=True, exist_ok=True)
        self.store.path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(self.store.load())
        self.store.path.write_text(json.dumps({"version": 99, "library": "x",
                                               "remaining": []}), encoding="utf-8")
        self.assertIsNone(self.store.load(), "版本不认的断点不能被当成可续跑的")
        self.store.path.write_text(json.dumps({"version": 1, "library": "x"})
                                   , encoding="utf-8")
        self.assertIsNone(self.store.load(), "形状不对的也不认")

    def test_summary_reports_a_count_not_the_whole_list(self):
        self.store.save(self.payload())
        summary = self.store.summary()
        self.assertEqual(summary["remaining"], 2)
        self.assertEqual(summary["library"], "lib-a")
        self.assertEqual(summary["reason"], "E_TEMP_BUDGET")

    def test_clear_is_idempotent(self):
        self.store.save(self.payload())
        self.assertTrue(self.store.clear())
        self.assertFalse(self.store.exists())
        self.assertFalse(self.store.clear())


# --------------------------------------------------------------------------- #
# 7. 断点：三个接口 + 明细保留
# --------------------------------------------------------------------------- #
def _paused_result(records, completed=1, job_id=None):
    counts = {"confirmed": completed, "archived_new": completed, "total": completed,
              "failed": 0, "remaining": len(records) - completed}
    items = [{"doi": record.doi, "title": record.title, "status": "archived_new",
              "stage": "SUCCESS"} for record in records[:completed]]
    return PipelineResult(ok=True, mode="two-stage", stage="PAUSED",
                          library_id="lib-a", job_id=job_id, counts=counts,
                          items=items, pause_reason="E_TEMP_BUDGET")


def _record_batch(count: int = 3) -> list:
    return [BibRecord(title="Paper %d" % index, doi="10.1234/ck.%d" % index,
                      first_author_family="Doe", year=2020 + index,
                      confirmation_status="confirmed", tier="A")
            for index in range(count)]


class _ManagerCase(unittest.IsolatedAsyncioTestCase):
    execute_fn = None

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.library = base / "lib"
        self.library.mkdir()
        web_dir = base / "web"
        web_dir.mkdir()
        (web_dir / "index.html").write_text("<!doctype html><html></html>",
                                            encoding="utf-8")
        self.config = PortableConfig()
        paths = init_portable_root(self.root)
        save_config(paths, self.config)
        database = Database(self.root)
        try:
            database.register_library("lib-a", "库 A", str(self.library))
        finally:
            database.close()
        self.pipeline = PipelineManager(self.root, config=self.config,
                                        execute_fn=self.execute_fn)
        self.handle = await start_server(self.root, web_dir, config=self.config,
                                         pipeline_manager=self.pipeline)
        self.base_url = "http://127.0.0.1:%d" % self.handle.port
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self.pipeline.shutdown(timeout=5.0)
        self._tmp.cleanup()

    def headers(self) -> dict:
        return {TOKEN_HEADER: self.handle.token}

    async def get_json(self, path: str):
        async with self.session.get(self.base_url + path,
                                    headers=self.headers()) as response:
            return response.status, await response.json()

    async def post_json(self, path: str, payload: dict | None = None):
        async with self.session.post(self.base_url + path, json=payload or {},
                                     headers=self.headers()) as response:
            return response.status, await response.json()

    async def delete(self, path: str):
        async with self.session.delete(self.base_url + path,
                                       headers=self.headers()) as response:
            return response.status, await response.json()

    async def wait_state(self, wanted, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        snapshot = {}
        while time.monotonic() < deadline:
            _status, snapshot = await self.get_json("/api/pipeline/status")
            if snapshot.get("state") in wanted:
                return snapshot
            await asyncio.sleep(0.02)
        self.fail("没有在 %.1fs 内进入 %s：%s" % (timeout, wanted, snapshot))


class CheckpointRouteTests(_ManagerCase):
    """暂停后断点可读；跑完自动清；DELETE 幂等；续跑借断点。"""

    def execute_fn(self, database, paths, config, library_id, records, *,
                   allow_network=True, should_stop=None, on_progress=None):
        # 第 1 条跑完（发一条带 item 的进度），第二条撞配额。
        on_progress({"index": 1, "total": len(records), "doi": records[0].doi,
                     "stage": "RUNNING", "counts": {"confirmed": 1, "total": 1},
                     "detail": "", "item": {"doi": records[0].doi,
                                            "title": records[0].title,
                                            "status": "archived_new",
                                            "stage": "SUCCESS"}})
        return _paused_result(records, completed=1)

    async def test_pause_leaves_a_readable_checkpoint(self):
        status, body = await self.post_json("/api/pipeline/start",
                                            {"library_id": "lib-a",
                                             "records": [r.to_dict() for r in _record_batch(3)]})
        self.assertEqual(status, 202, body)
        snapshot = await self.wait_state(("PAUSED",))
        self.assertEqual(snapshot["pause_reason"], "E_TEMP_BUDGET")
        self.assertEqual(len(snapshot["items"]), 1, "暂停也不能丢已经跑出来的明细")

        status, body = await self.get_json("/api/pipeline/checkpoint")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["has_checkpoint"], body)
        checkpoint = body["checkpoint"]
        self.assertEqual(checkpoint["library"], "lib-a")
        self.assertEqual(checkpoint["total"], 3)
        self.assertEqual(checkpoint["completed"], 1)
        self.assertEqual(checkpoint["remaining"], 2)
        self.assertEqual(checkpoint["state"], "PAUSED")
        self.assertEqual(checkpoint["reason"], "E_TEMP_BUDGET")
        # 服务重启后仍然读得到：新开一个管理器（等价于重启）直接读文件。
        fresh = PipelineManager(self.root, config=self.config)
        self.assertTrue(fresh.checkpoint_summary()["library"] == "lib-a")

    async def test_delete_clears_the_checkpoint(self):
        await self.post_json("/api/pipeline/start",
                             {"library_id": "lib-a",
                              "records": [r.to_dict() for r in _record_batch(2)]})
        await self.wait_state(("PAUSED",))
        status, body = await self.delete("/api/pipeline/checkpoint")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["cleared"])
        status, body = await self.get_json("/api/pipeline/checkpoint")
        self.assertFalse(body["has_checkpoint"])
        status, body = await self.delete("/api/pipeline/checkpoint")
        self.assertEqual(status, 200)
        self.assertFalse(body["cleared"], "重复放弃是幂等的")

    async def test_resume_without_a_checkpoint_is_404(self):
        status, body = await self.post_json("/api/pipeline/resume")
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_NO_CHECKPOINT")

    async def test_resume_runs_the_remaining_records(self):
        await self.post_json("/api/pipeline/start",
                             {"library_id": "lib-a",
                              "records": [r.to_dict() for r in _record_batch(3)]})
        await self.wait_state(("PAUSED",))
        status, body = await self.post_json("/api/pipeline/resume")
        self.assertEqual(status, 202, body)
        self.assertEqual(body["resumed"], 2)
        self.assertEqual(body["completed_before"], 1)
        self.assertEqual(body["total"], 3)
        resumed = await self.wait_state(("PAUSED", "DONE"))
        # 续跑从第 2 条开始：进度条接在原偏移上，而不是从 0 重数。
        self.assertEqual(resumed["progress"]["index"], 2)
        self.assertEqual(resumed["progress"]["total"], 3)
        # 断点的算术必须跟着偏移走：这一轮只跑了 2 条里的 1 条，整批是 3 条里的 2 条。
        status, body = await self.get_json("/api/pipeline/checkpoint")
        self.assertTrue(body["has_checkpoint"], body)
        self.assertEqual(body["checkpoint"]["completed"], 2)
        self.assertEqual(body["checkpoint"]["remaining"], 1,
                         "续跑后的剩余条数不能按本轮记录数算，否则会少记好几条")

    async def test_a_finished_batch_removes_its_checkpoint(self):
        self.pipeline._execute_fn = _done_execute
        status, _body = await self.post_json(
            "/api/pipeline/start",
            {"library_id": "lib-a",
             "records": [r.to_dict() for r in _record_batch(2)]})
        self.assertEqual(status, 202)
        await self.wait_state(("DONE",))
        status, body = await self.get_json("/api/pipeline/checkpoint")
        # 跑完还留着断点，界面会提供一次"续跑一份已经完成的批次"。
        self.assertFalse(body["has_checkpoint"])


def _done_execute(database, paths, config, library_id, records, *,
                  allow_network=True, should_stop=None, on_progress=None):
    items = []
    for index, record in enumerate(records, start=1):
        entry = {"doi": record.doi, "title": record.title,
                 "status": "archived_new", "stage": "SUCCESS"}
        items.append(entry)
        on_progress({"index": index, "total": len(records), "doi": record.doi,
                     "stage": "SUCCESS", "counts": {"archived_new": index,
                                                    "total": index},
                     "detail": "", "item": entry})
    counts = {"archived_new": len(records), "total": len(records), "remaining": 0}
    return PipelineResult(ok=True, mode="two-stage", stage="COMPLETED",
                          library_id=library_id, counts=counts, items=items)


class ErrorKeepsDetailsTests(_ManagerCase):
    """工作线程意外异常：不能把已经跑出来的明细清成"无条目"。"""

    def execute_fn(self, database, paths, config, library_id, records, *,
                   allow_network=True, should_stop=None, on_progress=None):
        for index, record in enumerate(records[:2], start=1):
            on_progress({"index": index, "total": len(records), "doi": record.doi,
                         "stage": "SUCCESS",
                         "counts": {"archived_new": index, "total": index},
                         "detail": "",
                         "item": {"doi": record.doi, "title": record.title,
                                  "status": "archived_new", "stage": "SUCCESS"}})
        raise RuntimeError("worker exploded")

    async def test_an_unexpected_failure_keeps_items_and_counts(self):
        status, _body = await self.post_json(
            "/api/pipeline/start",
            {"library_id": "lib-a",
             "records": [r.to_dict() for r in _record_batch(5)]})
        self.assertEqual(status, 202)
        snapshot = await self.wait_state(("ERROR",))
        self.assertEqual(len(snapshot["items"]), 2, "明细必须保留，绝不能清空")
        self.assertEqual(snapshot["counts"].get("total"), 2)
        self.assertEqual(snapshot["error"]["code"], "RuntimeError")

        status, body = await self.get_json("/api/pipeline/checkpoint")
        self.assertTrue(body["has_checkpoint"], body)
        self.assertEqual(body["checkpoint"]["state"], "ERROR")
        self.assertEqual(body["checkpoint"]["remaining"], 3)


# --------------------------------------------------------------------------- #
# 8. 源级熔断
# --------------------------------------------------------------------------- #
class _Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SourceHealthTrackerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _Clock()
        self.health = SourceHealthTracker(clock=self.clock)

    def test_three_consecutive_429_trigger_the_first_cooldown(self):
        for _ in range(2):
            self.health.record("openalex", code="RATE_LIMITED", http_status=429)
        self.assertEqual(self.health.admit("openalex"), (True, 0.0), "还没到阈值")
        self.health.record("openalex", code="RATE_LIMITED", http_status=429)
        allowed, remaining = self.health.admit("openalex")
        self.assertFalse(allowed)
        self.assertAlmostEqual(remaining, 60.0, places=1)

    def test_the_ladder_escalates_then_caps(self):
        for _ in range(3):
            self.health.record("s", code="RATE_LIMITED", http_status=429)
        self.assertAlmostEqual(self.health.remaining("s"), 60.0, places=1)
        for expected in (120.0, 300.0, 300.0):
            self.clock.advance(self.health.remaining("s") + 0.1)
            self.assertEqual(self.health.admit("s")[0], True, "到期必须半开放行一次")
            self.health.record("s", code="RATE_LIMITED", http_status=429)
            self.assertAlmostEqual(self.health.remaining("s"), expected, places=1)

    def test_a_successful_probe_resets_everything(self):
        for _ in range(3):
            self.health.record("s", code="RATE_LIMITED", http_status=429)
        self.clock.advance(61)
        self.assertTrue(self.health.admit("s")[0])
        self.health.record("s", code="CANDIDATES", http_status=200)
        self.assertFalse(self.health.is_cooling("s"))
        self.assertEqual(self.health.snapshot()["sources"]["s"]["rate_streak"], 0)
        # 归零之后下一次再触发又从 60 秒起步，而不是接着 300 秒。
        for _ in range(3):
            self.health.record("s", code="RATE_LIMITED", http_status=429)
        self.assertAlmostEqual(self.health.remaining("s"), 60.0, places=1)

    def test_five_transport_errors_trigger_a_sixty_second_cooldown(self):
        for _ in range(4):
            self.health.record("x", code="TRANSPORT_ERROR")
        self.assertTrue(self.health.admit("x")[0])
        self.health.record("x", code="TRANSPORT_ERROR")
        self.assertAlmostEqual(self.health.remaining("x"), 60.0, places=1)

    def test_other_failures_do_not_count_as_cooling_evidence(self):
        for _ in range(10):
            self.health.record("y", code="HTTP_404", http_status=404)
        self.assertFalse(self.health.is_cooling("y"))
        self.assertEqual(self.health.remaining("y"), 0.0)

    def test_snapshot_is_read_only_and_url_free(self):
        self.health.record("z", code="RATE_LIMITED", http_status=429)
        snapshot = self.health.snapshot()
        entry = snapshot["sources"]["z"]
        self.assertEqual(entry["rate_streak"], 1)
        self.assertNotIn("url", entry)
        self.assertEqual(self.health.reset("z"), None)
        self.assertEqual(self.health.snapshot()["sources"], {})


class _FlakyAdapter:
    """永远回 429 的源：用来验证"第 4 次调用不再发请求"。"""

    enabled = True

    def __init__(self, name="openalex", code="RATE_LIMITED", http_status=429) -> None:
        self.name = name
        self.code = code
        self.http_status = http_status
        self.calls = 0

    def fetch(self, **_kwargs):
        self.calls += 1
        return SourceResult(self.name, self.code, [], "rate limited",
                            http_status=self.http_status)


class SourceChainCooldownTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = _Clock()
        self.health = SourceHealthTracker(clock=self.clock)
        self.adapter = _FlakyAdapter()
        config = PortableConfig(source_order=["openalex"])
        self.chain = SourceChain([self.adapter], config, sleep=lambda _s: None,
                                 health=self.health)

    def test_a_cooling_source_is_skipped_without_a_request(self):
        for _ in range(3):
            self.chain.collect_candidates("10.1/x")
        self.assertEqual(self.adapter.calls, 3)
        candidates, trail = self.chain.collect_candidates("10.1/x")
        self.assertEqual(self.adapter.calls, 3, "冷却期一个请求都不该发出")
        self.assertEqual(candidates, [])
        skipped = [row for row in trail if row["code"] == "COOLDOWN_SKIPPED"]
        self.assertEqual(len(skipped), 1, trail)
        self.assertEqual(skipped[0]["source"], "openalex")
        self.assertGreater(skipped[0]["cooldown_remaining"], 0)
        self.assertIn("冷却", skipped[0]["detail"])

    def test_the_source_returns_after_the_cooldown_expires(self):
        for _ in range(3):
            self.chain.collect_candidates("10.1/x")
        self.clock.advance(61)
        self.chain.collect_candidates("10.1/x")
        self.assertEqual(self.adapter.calls, 4, "半开探测必须真的再发一次请求")

    def test_l2_gating_is_untouched_by_the_tracker(self):
        # 开关关着：L2 一个请求都不发，与熔断状态无关。
        from litman.acquisition.sources import LastResortShadowAdapter

        shadow = LastResortShadowAdapter(enabled=False)
        chain = SourceChain([self.adapter, shadow],
                            PortableConfig(source_order=["openalex"]),
                            sleep=lambda _s: None, health=self.health)
        _rows, trail = chain.collect_last_resort_candidates("10.1/x", l1_exhausted=True)
        codes = {row["source"]: row["code"] for row in trail}
        self.assertEqual(codes.get(shadow.name), "SKIPPED_DISABLED")
        _rows, trail = chain.collect_last_resort_candidates("10.1/x", l1_exhausted=False)
        codes = {row["source"]: row["code"] for row in trail}
        self.assertEqual(codes.get(shadow.name), "SKIPPED_L1_NOT_EXHAUSTED")


class CooldownTelemetryTests(unittest.TestCase):
    def test_cooldown_skips_reach_source_attempts_with_the_remaining_seconds(self):
        seen: list = []

        def recorder(source, url, status, code, detail=""):
            seen.append((source, url, status, code, detail))

        _note_cooldown_skips([
            {"source": "openalex", "code": "COOLDOWN_SKIPPED",
             "cooldown_remaining": 42.0,
             "detail": "源处于冷却期，剩余 42 秒，本次不发请求"},
            {"source": "europepmc", "code": "CANDIDATES"},
        ], recorder)
        self.assertEqual(len(seen), 1, "只有冷却跳过才落记录")
        source, url, status, code, detail = seen[0]
        self.assertEqual((source, url, status, code), ("openalex", "", None,
                                                      "COOLDOWN_SKIPPED"))
        self.assertIn("42", detail)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
