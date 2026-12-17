"""V3.4.1 Wave 22：中止即时响应、明确的「正在中止…」状态、版本号三处一致。

这一波只解决一件事——**按下「中止」之后的那几十秒**。以前的取消是"协作式"的
但不够快：一次在途 HTTP 请求要等满 20 秒超时，退避用的 ``time.sleep`` 叫不醒，
就算叫醒了，回退链还要把 Crossref → Europe PMC → DataCite 走完。用户看到的
是"点了没反应"，于是要么连点，要么以为死机。

四组断言，各守一条底线：

1. **等一秒都要能被打断。** ``_wait_delay`` 用 ``cancel_event.wait`` 代替
   ``time.sleep``，事件一置位立刻返回 ``False``；``enrich.py`` 里除了它自己，
   再不许出现裸的 ``time.sleep``（AST 检查，防止以后随手加回去）。
2. **取消之后一发请求都不许多发。** B1 在 OpenAlex 那一发上取消 → 零回退源、
   零重试；B2 在标题搜索那一发上取消 → 零回退源；``_relay_batch`` 在两个回退源
   之间取消 → 后面的源与 25 次 DataCite 单查全部不发生。而且**取消的批次/条目
   一条都不许落盘**：半途而废的查询不是"查无此文"，``not_found`` 会粘住。
3. **"正在中止"与"已中止"是两个状态。** ``AdoptManager`` 在取消窗口里必须
   报 ``running=True, cancelling=True, eta_ms=None, cancel_elapsed_ms>=0``；
   线程退出后才是 ``running=False, cancelling=False, cancelled=True``。取消中
   还继续倒计时「预计剩余 39:12」是最误导人的那种"活着"。
4. **前端契约与版本号。** 按钮 disabled + 旋转环 + 「正在中止…」、徽章只在
   ``running && cancelling`` 时出现、「已中止」只在 ``!running && cancelled``
   时出现、英文词条齐全、CSS 有呼吸与旋转两套动画且尊重 prefers-reduced-motion、
   三处版本号都是当前版本（Wave 24 起为 ``3.5.0``）。

全程离线：假 client 记录每一条 URL，没有真实网络。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)
from tests.ui_source import read_page_source  # noqa: E402

import litman  # noqa: E402
# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402
from litman.adoption import enrich_doi_bibliography, resolve_missing_dois  # noqa: E402
from litman.adoption.enrich import (  # noqa: E402
    CROSSREF_WORKS,
    DATACITE_DOIS,
    EUROPEPMC_SEARCH,
    UrllibJsonClient,
    _get_with_retry,
    _relay_batch,
    _wait_delay,
)
from litman.db import Database  # noqa: E402
from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402
from litman.server.library_adopt_api import AdoptManager  # noqa: E402

ENRICH = SRC / "litman" / "adoption" / "enrich.py"
ADOPT_API = SRC / "litman" / "server" / "library_adopt_api.py"
UI_PAGE = REPO / "ui" / "src" / "pages" / "LibraryPage.tsx"
UI_TYPES = REPO / "ui" / "src" / "types.ts"
UI_EN = REPO / "ui" / "src" / "i18n" / "en.ts"
UI_CSS = REPO / "ui" / "src" / "styles" / "library.css"
UI_PKG = REPO / "ui" / "package.json"

#: 与 Wave 17~21 同一条规矩：个人路径一律片段拼接，连单个关键词都拼不出来。
LEAK_PATTERNS = (
    "C:" + "\\" + "Users" + "\\" + "Me" + "teor",
    "C:/" + "Users" + "/" + "Me" + "teor",
    "E:" + "\\" + "Soft" + "wares",
    "F:" + "\\" + "Papers" + "Back",
    "D:" + "\\" + "Apps" + "\\" + "Zot" + "ero",
    "__" + "Matters" + "__",
)


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


class _Portable:
    """最小 portable root + library + DB：B 阶段不需要真的 PDF。"""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.root = base / "portable"
        self.root.mkdir(parents=True, exist_ok=True)
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.library = base / "library"
        self.library.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.root)
        self.db.register_library("main", "Main", str(self.library))

    def work(self, *, doi, title, rel, family="Smith", year=2020) -> int:
        path = self.library / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake\n")
        stat = path.stat()
        work_id = self.db.upsert_work(doi=doi, title=title, first_author_family=family,
                                      year=year, bib={"adopt_method": "adopt_pdf_doi"})
        file_id = self.db.upsert_file(
            library_id="main", rel_path=rel, size_bytes=stat.st_size,
            sha256="0" * 64, mtime_ns=stat.st_mtime_ns,
            tech_state="VERIFIED", validator_version="test")
        self.db.link_work_file(work_id, file_id, "main", is_primary=True)
        return work_id

    def bibs(self) -> list:
        rows = self.db._conn.execute("SELECT bib_json FROM works ORDER BY id").fetchall()
        return [json.loads(row["bib_json"] or "{}") for row in rows]

    def close(self) -> None:
        self.db.close()


class _Client:
    """``client.get(url) -> (status, payload)``，并把每条 URL 都记下来。"""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[str] = []

    def get(self, url: str) -> tuple:
        self.calls.append(url)
        return self.handler(url)

    def hits(self, needle: str) -> list:
        return [url for url in self.calls if needle in url]


class _CancelOnFirstCall:
    """第一发请求在途时"用户按下了中止"——之后每一条 URL 都记在账上。"""

    def __init__(self, event: threading.Event, reply=(0, {})) -> None:
        self.event = event
        self.reply = reply
        self.calls: list[str] = []

    def __call__(self, url: str) -> tuple:
        self.calls.append(url)
        self.event.set()
        return self.reply


# --------------------------------------------------------------------------- #
# 1. 可中断的等待
# --------------------------------------------------------------------------- #


class InterruptibleWaitTests(unittest.TestCase):
    def test_an_already_set_event_wakes_the_wait_inside_fifty_milliseconds(self):
        event = threading.Event()
        event.set()
        started = time.monotonic()
        completed = _wait_delay(30.0, event)
        elapsed_ms = (time.monotonic() - started) * 1000
        self.assertFalse(completed, "被打断的等待必须返回 False，调用方据此停下")
        self.assertLess(elapsed_ms, 50.0,
                        "已置位的取消事件不该还要等 30 秒：%.1fms" % elapsed_ms)

    def test_an_event_that_fires_mid_wait_still_returns_immediately(self):
        event = threading.Event()
        threading.Timer(0.02, event.set).start()
        started = time.monotonic()
        completed = _wait_delay(30.0, event)
        elapsed_ms = (time.monotonic() - started) * 1000
        self.assertFalse(completed)
        self.assertLess(elapsed_ms, 500.0,
                        "睡觉期间置位的事件必须立刻唤醒（30 秒的 1/60 以内）：%.1fms"
                        % elapsed_ms)

    def test_without_an_event_the_delay_still_runs_and_reports_completion(self):
        started = time.monotonic()
        completed = _wait_delay(0.02, None)
        elapsed_ms = (time.monotonic() - started) * 1000
        self.assertTrue(completed, "没有取消事件时等待必须正常走完")
        self.assertGreaterEqual(elapsed_ms, 15.0)

    def test_a_zero_delay_without_cancellation_returns_true(self):
        self.assertTrue(_wait_delay(0, None))
        event = threading.Event()
        self.assertTrue(_wait_delay(0, event))
        event.set()
        self.assertFalse(_wait_delay(0, event))

    def test_the_retry_helper_spends_no_second_attempt_after_a_cancel(self):
        event = threading.Event()
        client = _Client(_CancelOnFirstCall(event, reply=(503, {})))
        status, payload = _get_with_retry(client, "https://api.crossref.org/works",
                                          attempts=3, polite_delay=0.5,
                                          cancel_event=event)
        self.assertEqual((status, payload), (0, {}))
        self.assertEqual(len(client.calls), 1, "取消之后不许再发第二次尝试")

    def test_enrich_keeps_no_bare_sleep_outside_the_interruptible_wait(self):
        """AST 守卫：``time.sleep`` 只许活在 ``_wait_delay`` 里面。

        以后谁想"就加一个礼貌延迟"，只能走 ``_wait_delay``——否则 中止 又会
        变成"点了没反应"，而那种回归在功能测试里是看不见的。
        """
        tree = ast.parse(ENRICH.read_text(encoding="utf-8"))
        offenders: list = []
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef):
                continue
            for node in ast.walk(function):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                    continue
                owner = node.func.value
                if (node.func.attr == "sleep" and isinstance(owner, ast.Name)
                        and owner.id == "time" and function.name != "_wait_delay"):
                    offenders.append("%s:%d" % (function.name, node.lineno))
        self.assertEqual(offenders, [], "裸 time.sleep 会让中止重新变成「卡住」")
        self.assertNotIn("time.sleep(polite_delay", ENRICH.read_text(encoding="utf-8"))

    def test_the_http_timeout_is_ten_seconds(self):
        """20 秒 × 3 次重试 = 一分钟，正好是"中止像卡死"的那一分钟。"""
        self.assertEqual(UrllibJsonClient().timeout, 10.0)


# --------------------------------------------------------------------------- #
# 2. 取消之后零额外请求
# --------------------------------------------------------------------------- #


class B1CancelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pack = _Portable(Path(self._tmp.name))
        self.addCleanup(self.pack.close)
        for index in range(3):
            self.pack.work(doi="10.5555/cancel.%02d" % index,
                           title="Cancelled work %02d" % index,
                           rel="c-%02d.pdf" % index)

    def test_a_cancel_during_the_openalex_round_costs_no_relay_and_no_retry(self):
        event = threading.Event()
        client = _Client(_CancelOnFirstCall(event, reply=(0, {})))
        started = time.monotonic()
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         cancel_event=event, polite_delay=0.5)
        elapsed = time.monotonic() - started

        self.assertEqual(len(client.calls), 1, "取消之后一次重试都不许发")
        self.assertEqual(client.hits(CROSSREF_WORKS), [], "不许再进 Crossref")
        self.assertEqual(client.hits(EUROPEPMC_SEARCH), [], "不许再进 Europe PMC")
        self.assertEqual(client.hits(DATACITE_DOIS), [], "不许再进 DataCite")
        self.assertLess(elapsed, 0.5, "连第一次退避（0.5s）都不该睡完：%.2fs" % elapsed)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["transient_errors"], 0,
                         "取消不是瞬态失败，不许记进统计")
        self.assertEqual(result["enriched"], 0)
        self.assertEqual(result["not_found"], 0, "半途而废的查询不是「查无此文」")

        for bib in self.pack.bibs():
            self.assertNotIn("adopt_bib_enriched", bib,
                             "取消的批次一条都不许落盘——not_found 会粘住")

    def test_the_relay_stops_between_sources_instead_of_asking_all_three(self):
        event = threading.Event()

        def handler(url: str) -> tuple:
            # Crossref 回 200 但什么都没命中；就在这一刻用户按了中止。
            event.set()
            return 200, {"message": {"items": []}}

        client = _Client(handler)
        dois = ["10.5555/relay.%02d" % index for index in range(5)]
        records: dict = {}
        answered = _relay_batch(client, dois, records, _QuotaDouble(),
                               polite_delay=0, cancel_event=event)
        self.assertTrue(answered)
        self.assertEqual(len(client.hits(CROSSREF_WORKS)), 1)
        self.assertEqual(client.hits(EUROPEPMC_SEARCH), [], "回退链必须就地停下")
        self.assertEqual(client.hits(DATACITE_DOIS), [],
                         "25 次 DataCite 单查是取消后最不该付的账")

    def test_datacite_single_lookups_stop_after_the_first_cancelled_one(self):
        event = threading.Event()
        state = {"calls": 0}

        def handler(url: str) -> tuple:
            state["calls"] += 1
            if "api.datacite.org" in url:
                event.set()  # 第一发 DataCite 在途时按下中止
            return 200, {"message": {"items": []}} if "crossref" in url else {}

        client = _Client(handler)
        dois = ["10.5555/dc.%02d" % index for index in range(6)]
        _relay_batch(client, dois, {}, _QuotaDouble(), polite_delay=0,
                     cancel_event=event)
        self.assertEqual(len(client.hits(DATACITE_DOIS)), 1,
                         "取消后只允许那一条已经在途的单查")


class _QuotaDouble:
    """``_relay_batch`` 只用到 ``note``；给它一个不会说谎的最小实现。"""

    def __init__(self) -> None:
        self.sources = {"openalex": 0, "crossref": 0, "europepmc": 0, "datacite": 0}

    def note(self, source: str, count: int = 1) -> None:
        if count:
            self.sources[source] = self.sources.get(source, 0) + int(count)


class B2CancelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pack = _Portable(Path(self._tmp.name))
        self.addCleanup(self.pack.close)
        for index in range(3):
            self.pack.work(doi=None, title="A very long title worth looking up %02d" % index,
                           rel="u-%02d.pdf" % index)

    def test_a_cancel_during_the_openalex_search_costs_no_fallback_source(self):
        event = threading.Event()
        client = _Client(_CancelOnFirstCall(event, reply=(0, {})))
        started = time.monotonic()
        result = resolve_missing_dois(self.pack.db, "main", client=client,
                                      cancel_event=event, polite_delay=0.5)
        elapsed = time.monotonic() - started

        self.assertEqual(len(client.calls), 1)
        self.assertEqual(client.hits(CROSSREF_WORKS), [])
        self.assertEqual(client.hits(EUROPEPMC_SEARCH), [])
        self.assertLess(elapsed, 0.5)
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(result["not_found"], 0)
        self.assertEqual(result["transient_errors"], 0)
        self.assertEqual(result["candidates"], [])
        for bib in self.pack.bibs():
            self.assertNotIn("adopt_doi_lookup", bib,
                             "取消的条目不许被标成 not_found / unverified")

    def test_every_row_is_left_pending_so_the_next_run_asks_again(self):
        event = threading.Event()
        client = _Client(_CancelOnFirstCall(event, reply=(0, {})))
        resolve_missing_dois(self.pack.db, "main", client=client,
                             cancel_event=event, polite_delay=0)
        rows = self.pack.db._conn.execute(
            "SELECT COUNT(*) AS n FROM works WHERE doi IS NULL").fetchone()
        self.assertEqual(int(rows["n"]), 3, "取消不该改动任何一行")


# --------------------------------------------------------------------------- #
# 3. AdoptManager 的取消窗口
# --------------------------------------------------------------------------- #


class AdoptManagerCancelWindowTests(unittest.IsolatedAsyncioTestCase):
    def _start_blocked_manager(self, paths):
        manager = AdoptManager()
        gate = threading.Event()
        entered = threading.Event()

        def fake_run(database, portable_root, library_id, **kwargs):
            entered.set()
            self.assertTrue(gate.wait(10), "测试闸门没被放开")
            return {"adopted": 0, "updated": 0, "skipped": 0, "with_doi": 0,
                    "without_doi": 0, "enriched": 0, "resolved_dois": 0,
                    "corrupt": 0, "single_page": 0, "report_path": None,
                    "cancelled": True}

        patcher = mock.patch("litman.adoption.run_adoption", side_effect=fake_run)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertTrue(manager.start(paths.root, "lib-a", enrich_bib=False,
                                      resolve_doi=False, enrich_only=False,
                                      workers=1))
        return manager, gate, entered

    async def test_the_window_reports_cancelling_until_the_thread_really_exits(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = init_portable_root(Path(tmp) / "portable")
            Database(paths.root).close()
            manager, gate, entered = self._start_blocked_manager(paths)
            for _ in range(400):
                if entered.is_set():
                    break
                await asyncio.sleep(0.01)
            self.assertTrue(entered.is_set())

            # 让 ETA 本来"算得出来"：total=100 / processed=10。
            manager._on_progress({"phase": "B1", "total": 100, "processed": 10})
            before = manager.snapshot()
            self.assertTrue(before["running"])
            self.assertFalse(before["cancelling"])
            self.assertIsNotNone(before["eta_ms"], "取消前 ETA 本来是有值的")

            self.assertTrue(manager.cancel(), "运行中的任务必须接受取消")
            during = manager.snapshot()
            self.assertTrue(during["running"], "线程还在收尾，running 不许提前变 False")
            self.assertTrue(during["cancelling"], "必须有一个独立的「正在中止」状态")
            self.assertIsNone(during["eta_ms"], "取消中不许再倒计时「预计剩余」")
            self.assertIsNotNone(during["cancel_elapsed_ms"])
            self.assertGreaterEqual(during["cancel_elapsed_ms"], 0)
            self.assertTrue(during["cancelled"], "旧的 cancelled 语义要保持兼容")

            gate.set()
            for _ in range(600):
                if not manager.busy():
                    break
                await asyncio.sleep(0.01)

            final = manager.snapshot()
            self.assertFalse(final["running"])
            self.assertFalse(final["cancelling"], "线程退出后「正在中止」必须收起来")
            self.assertTrue(final["cancelled"])
            self.assertIsNone(final["cancel_elapsed_ms"])
            self.assertEqual(final["phase"], "done")

    async def test_cancel_on_an_idle_manager_is_a_no_op(self):
        manager = AdoptManager()
        self.assertFalse(manager.cancel())
        snapshot = manager.snapshot()
        self.assertFalse(snapshot["cancelling"])
        self.assertFalse(snapshot["cancelled"])
        self.assertIsNone(snapshot["cancel_elapsed_ms"])
        self.assertTrue(snapshot["cancelling"] is False)

    def test_a_phase_callback_cannot_clear_the_cancel_window(self):
        """子阶段只许报计数，不许替用户"取消取消"。"""
        manager = AdoptManager()
        manager._state.update({"running": True, "phase": "B1",
                               "cancel_requested_at": "2026-12-07T10:00:00.000+00:00"})
        manager._on_progress({"phase": "B1", "processed": 5, "total": 10,
                              "cancelling": False, "cancel_requested_at": None})
        snapshot = manager.snapshot()
        self.assertTrue(snapshot["cancelling"])
        self.assertIsNotNone(snapshot["cancel_requested_at"])


# --------------------------------------------------------------------------- #
# 4. 前端契约与版本号
# --------------------------------------------------------------------------- #


class FrontendContractTests(unittest.TestCase):
    def test_the_payload_type_declares_the_cancel_window(self):
        text = read_types(UI_TYPES)
        self.assertIn("cancelling?: boolean;", text)
        self.assertIn("cancel_elapsed_ms?: number | null;", text)
        self.assertIn("export type AdoptStatusPayload = AdoptStatus;", text)

    def test_the_stop_button_switches_to_a_disabled_cancelling_state(self):
        page = read_page_source(UI_PAGE)
        self.assertIn('t("正在中止…")', page)
        self.assertIn("disabled={adoptCancelling}", page)
        self.assertIn("adopt-spinner", page, "按钮里必须有旋转指示器")
        self.assertIn("is-cancelling", page)

    def test_the_cancelling_badge_only_shows_while_the_job_is_still_running(self):
        page = read_page_source(UI_PAGE)
        self.assertIn("adoptCancelling", page)
        self.assertIn("adopt-cancelling-badge", page)
        self.assertIn("adoptStatus.cancelled && !adoptRunning", page,
                      "「已中止」只许在真的停下之后出现")

    def test_the_eta_is_replaced_by_a_live_waiting_hint(self):
        page = read_page_source(UI_PAGE)
        self.assertIn("const adoptEta = adoptCancelling ? null : adoptStatus?.eta_ms ?? null;",
                      page, "取消中必须把预计剩余摘掉")
        self.assertIn("已入库条目不会丢失", page)
        self.assertIn("{ secs: adoptCancelSecs }", page)
        self.assertIn("cancel_elapsed_ms", page, "等待秒数以服务端为准")

    def test_english_entries_cover_the_new_copy(self):
        text = UI_EN.read_text(encoding="utf-8")
        self.assertIn('"正在中止…": "Stopping…"', text)
        self.assertIn("正在中止：等待当前网络请求/批次安全落盘后停止", text)
        self.assertIn("waited {secs}s", text)

    def test_the_css_animates_kindly_and_respects_reduced_motion(self):
        text = UI_CSS.read_text(encoding="utf-8")
        self.assertIn("@keyframes lm-adopt-breathe", text)
        self.assertIn("@keyframes lm-adopt-spin", text)
        self.assertIn(".btn.is-cancelling:disabled", text)
        self.assertIn("prefers-reduced-motion: reduce", text)
        self.assertIn("animation: none;", text)

    def test_version_is_the_same_in_all_three_places(self):
        self.assertEqual(litman.__version__, "4.5.0")
        project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(project["project"]["version"], litman.__version__)
        package = json.loads(UI_PKG.read_text(encoding="utf-8"))
        self.assertEqual(package["version"], litman.__version__)
        self.assertNotIn('__version__ = "3.4.0"', (SRC / "litman" / "__init__.py")
                         .read_text(encoding="utf-8"))

    def test_the_release_note_in_the_packaging_test_follows_the_bump(self):
        text = (REPO / "tests" / "test_v30_m4_packaging_release.py").read_text(
            encoding="utf-8")
        self.assertIn('"4.5.0"', text, "打包验收必须断言当前版本，不是历史版本")


class NoPrivatePathLeakTests(unittest.TestCase):
    """红线：本波新增/改动的文本里不许出现任何本机个人路径。"""

    def test_touched_files_carry_no_personal_path(self):
        for path in (ENRICH, ADOPT_API, UI_PAGE, UI_TYPES, UI_EN, UI_CSS):
            text = read_page_source(path)
            for pattern in LEAK_PATTERNS:
                self.assertNotIn(pattern, text, "%s 泄露了个人路径片段" % path.name)


if __name__ == "__main__":  # pragma: no cover - 手工跑单文件时用
    unittest.main()
