"""V2.1-T2：TUI 无人值守体验、GROBID 离线启用、实时进度与失败原因（纯离线）。

全部用例不发起任何真实外网请求，也**绝不连本机 8070 的真实 GROBID**：
`pdf_grobid.is_alive` 在每个用例里都被替换成桩或"应断言失败"的哨兵。
"""

import asyncio
import contextlib
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import textual  # noqa: F401
    HAS_TEXTUAL = True
except Exception:  # noqa: BLE001
    HAS_TEXTUAL = False

from litman.discovery import BibRecord, doi_storage  # noqa: E402
from litman.pipeline import DiscoveryResult, PipelineResult  # noqa: E402

DOI_ALPHA = "10.1234/alpha"
DOI_BETA = "10.1234/beta"
DOI_GAMMA = "10.1234/gamma"
TITLE_ALPHA = "Chromatin assembly pathways in dividing cells"


@contextlib.asynccontextmanager
async def running_app(root, *, grobid_alive=False):
    """挂载工作台；`grobid_alive` 决定桩返回什么（默认"没装 GROBID"）。"""
    from litman.tui.app import LitmanApp

    with mock.patch("litman.discovery.pdf_grobid.is_alive", return_value=grobid_alive):
        app = LitmanApp(root)
        async with app.run_test() as pilot:
            await pilot.pause()
            yield app, pilot


class _Base(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.lib_a = self.base / "lib-a"
        self.lib_a.mkdir()

        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))

    def register(self, app, library_id="lib-a", name="A"):
        ok, message = app.register_library(library_id, name, str(self.lib_a))
        self.assertTrue(ok, message)

    def doi_file(self, *dois, name="dois.txt") -> Path:
        path = self.base / name
        path.write_text("\n".join(dois) + "\n", encoding="utf-8")
        return path

    def set_mode(self, app, mode="unattended"):
        app.config.workflow_mode = mode


# --------------------------------------------------------------------------- #
# 1. GROBID：默认勾选，但启动与解析都不许偷偷探测
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class GrobidCheckboxTests(_Base):
    async def test_checkbox_defaults_on_without_any_probe_on_mount(self):
        from textual.widgets import Checkbox

        attempts = []
        real_connect = socket.socket.connect
        real_getaddrinfo = socket.getaddrinfo

        def spy_connect(sock, address, *args, **kwargs):
            attempts.append(("connect", address))
            return real_connect(sock, address, *args, **kwargs)

        def spy_getaddrinfo(host, *args, **kwargs):
            attempts.append(("getaddrinfo", host))
            return real_getaddrinfo(host, *args, **kwargs)

        with mock.patch.object(socket.socket, "connect", spy_connect), \
                mock.patch.object(socket, "getaddrinfo", spy_getaddrinfo), \
                mock.patch("litman.discovery.pdf_grobid.is_alive",
                           side_effect=AssertionError("on_mount 不得探测 GROBID")), \
                mock.patch("litman.discovery.health.detect_grobid_status",
                           side_effect=AssertionError("on_mount 不得探测 GROBID")):
            from litman.tui.app import LitmanApp

            app = LitmanApp(self.root)
            async with app.run_test() as pilot:
                await pilot.pause()
                box = app.query_one("#pane-discovery-view").query_one(
                    "#discover-grobid", Checkbox)
                self.assertTrue(box.value, "GROBID 复选框默认必须勾选")
                self.assertIn("离线预览与联网检索均生效", str(box.label))
                await pilot.press("q")
        self.assertEqual(attempts, [], "启动阶段不允许任何 socket 连接")

    async def test_run_offline_passes_checkbox_value_through(self):
        from textual.widgets import Checkbox, Input

        path = self.doi_file(DOI_ALPHA)
        captured = []

        def fake_discovery(input_path, **kwargs):
            captured.append(kwargs)
            return DiscoveryResult(input_kind="doi_list", source_path=str(input_path),
                                   records=[], confirmed=[], review=[], not_found=[],
                                   tier_counts={"A": 0, "B": 0, "C": 0, "DIRECT": 0},
                                   grobid_used=bool(kwargs.get("use_grobid")))

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-path-input", Input).value = str(path)
            box = view.query_one("#discover-grobid", Checkbox)

            with mock.patch("litman.tui.discovery_view.run_discovery",
                            side_effect=fake_discovery):
                box.value = False
                self.assertTrue(view.run_offline())
                self.assertFalse(captured[-1]["use_grobid"], "关掉必须真的关掉")
                self.assertTrue(captured[-1]["offline"])

                box.value = True
                self.assertTrue(view.run_offline())
                self.assertTrue(captured[-1]["use_grobid"], "勾选必须真的透传")
            await pilot.press("q")
        self.assertEqual(len(captured), 2)


# --------------------------------------------------------------------------- #
# 2. 一键无人值守：端到端 + 全局防重入 + 实时进度 + 按钮恢复
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class UnattendedUxTests(_Base):
    class _Harness:
        """把 run_pipeline 挂在闸门上，让用例能在"运行中"这段时间做断言。"""

        def __init__(self):
            self.calls = []
            self.started = threading.Event()
            self.release = threading.Event()

    def _pipeline_stub(self, harness, *, progress_events=None):
        events = progress_events if progress_events is not None else [
            {"phase": "stage2", "index": 1, "total": 2, "doi": DOI_ALPHA,
             "stage": "RUNNING",
             "counts": {"archived_new": 2, "short_circuited_existing": 3, "failed": 6},
             "detail": ""},
        ]

        def fake(target, **kwargs):
            harness.calls.append((Path(target), kwargs))
            harness.started.set()
            on_progress = kwargs.get("on_progress")
            for event in events:
                if on_progress is not None:
                    on_progress(event)
            harness.release.wait(10)
            return PipelineResult(ok=True, mode="unattended", stage="COMPLETED",
                                  library_id=kwargs.get("library_id"), job_id=7,
                                  counts={"archived_new": 2, "short_circuited_existing": 3,
                                          "failed": 6, "total": 5}, items=[])

        return fake

    async def _await_started(self, harness, pilot) -> bool:
        """等工作线程真正进入 run_pipeline —— 不能用 Event.wait 阻塞事件循环。"""
        for _ in range(300):
            if harness.started.is_set():
                return True
            await pilot.pause()
            await asyncio.sleep(0.01)
        return harness.started.is_set()

    async def test_end_to_end_run_blocks_second_job_and_restores_buttons(self):
        from textual.widgets import Button, Input

        harness = self._Harness()
        path = self.doi_file(DOI_ALPHA, DOI_BETA)
        async with running_app(self.root) as (app, pilot):
            self.register(app)
            self.set_mode(app, "unattended")
            view = app.query_one("#pane-discovery-view")
            acquire = app.query_one("#pane-acquisition")
            view.query_one("#discover-path-input", Input).value = str(path)

            with mock.patch("litman.pipeline.run_pipeline",
                            side_effect=self._pipeline_stub(harness)):
                ok, message = view.run_unattended()
                self.assertTrue(ok, message)
                self.assertTrue(await self._await_started(harness, pilot),
                                "run_pipeline 未被调用")
                await pilot.pause()

                # -- 实时进度：不再是 5 分钟静默（先取值，后面会被拒绝提示覆盖）--
                progress_status = str(app.query_one("#discover-status").render())
                self.assertIn("[1/2]", progress_status)
                self.assertIn(DOI_ALPHA, progress_status)
                self.assertIn("失败 6", progress_status)

                # -- 运行中：全局锁 + 两个页签都拒绝再起一个作业 --
                self.assertTrue(app.pipeline_busy)
                self.assertTrue(view.query_one("#discover-run-all", Button).disabled)
                self.assertTrue(view.query_one("#discover-push", Button).disabled)
                self.assertTrue(acquire.query_one("#acquire-run", Button).disabled)

                again_ok, again_msg = view.run_unattended()
                self.assertFalse(again_ok)
                self.assertIn("已有批次作业在运行中", again_msg)

                app.push_confirmed_records([
                    BibRecord(doi=DOI_BETA, title=TITLE_ALPHA,
                              first_author_family="Smith", year=2020,
                              confirmation_status="confirmed", tier="A")])
                self.assertFalse(acquire.execute_queue(), "另一页签必须被拒绝")
                self.assertIn("已有批次作业在运行中",
                              str(app.query_one("#acq-status").render()))

                harness.release.set()
                await app.workers.wait_for_complete()
                await pilot.pause()

            self.assertEqual(len(harness.calls), 1, "零重复作业：run_pipeline 只能被调一次")
            target, kwargs = harness.calls[0]
            self.assertEqual(target, path.resolve(), "无预设结果时必须从输入端到端跑")
            self.assertEqual(kwargs["mode"], "unattended")
            self.assertTrue(callable(kwargs.get("on_progress")))
            self.assertIsInstance(kwargs.get("use_grobid"), bool)

            self.assertFalse(app.pipeline_busy, "作业结束必须释放全局锁")
            for selector in ("#discover-run-all", "#discover-push", "#discover-offline",
                             "#discover-search"):
                self.assertFalse(view.query_one(selector, Button).disabled, selector)
            self.assertFalse(acquire.query_one("#acquire-run", Button).disabled)
            self.assertIn("无人值守完成", str(app.query_one("#discover-status").render()))
            await pilot.press("q")

    async def test_confirmed_records_are_reused_instead_of_re_queried(self):
        from textual.widgets import Input, TextArea

        harness = self._Harness()
        async with running_app(self.root) as (app, pilot):
            self.register(app)
            self.set_mode(app, "unattended")
            view = app.query_one("#pane-discovery-view")
            # 先做一次离线预览（DOI 清单 → 直接 confirmed），再点无人值守
            view.query_one("#discover-text-area", TextArea).text = "%s\n" % DOI_ALPHA
            self.assertTrue(view.run_offline())
            self.assertEqual(len(view.result.confirmed), 1)
            view.query_one("#discover-path-input", Input).value = ""

            with mock.patch("litman.pipeline.run_pipeline",
                            side_effect=self._pipeline_stub(harness)):
                ok, message = view.run_unattended()
                self.assertTrue(ok, message)
                self.assertTrue(await self._await_started(harness, pilot))
                harness.release.set()
                await app.workers.wait_for_complete()
                await pilot.pause()

            target, kwargs = harness.calls[0]
            self.assertEqual(target.name, "unattended-batch.json",
                             "已确认条目应落盘成批次，跳过重复查 DOI")
            self.assertTrue(target.is_file())
            self.assertEqual(kwargs["mode"], "unattended")
            await pilot.press("q")

    async def test_two_stage_mode_still_refuses_before_any_work(self):
        from textual.widgets import Input

        path = self.doi_file(DOI_ALPHA)
        async with running_app(self.root) as (app, pilot):
            self.register(app)
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-path-input", Input).value = str(path)
            ok, message = view.run_unattended()
            self.assertFalse(ok)
            self.assertIn("两段式", message)
            self.assertFalse(app.pipeline_busy)
            await pilot.press("q")


# --------------------------------------------------------------------------- #
# 3. 页签 2：进度回调 + jobs.stage 如实展示
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class AcquireProgressTests(_Base):
    def _push(self, app, doi):
        app.push_confirmed_records([
            BibRecord(doi=doi, title=TITLE_ALPHA, first_author_family="Smith",
                      year=2020, confirmation_status="confirmed", tier="A")])

    async def test_offline_queue_reports_progress_and_job_stage(self):
        async with running_app(self.root) as (app, pilot):
            self.register(app)
            self._push(app, DOI_ALPHA)
            view = app.query_one("#pane-acquisition")
            self.assertTrue(view.execute_queue())
            self.assertTrue(app.pipeline_busy, "执行队列也必须拿全局锁")
            await app.workers.wait_for_complete()
            await pilot.pause()

            self.assertFalse(app.pipeline_busy)
            table = app.query_one("#acquisition-table")
            row = table.get_row_at(0)
            self.assertEqual(str(row[2]), "COMPLETED", "jobs.stage 必须如实展示")
            self.assertEqual(str(row[3]), "DONE")
            await pilot.press("q")


# --------------------------------------------------------------------------- #
# 4. 页签 4：中文失败原因 + 标题补全
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class ReviewExplanationTests(_Base):
    CODES = ("FORBIDDEN", "HTML_NOT_PDF", "NO_OA_CANDIDATE", "TRANSPORT_ERROR",
             "NEED_REVIEW")

    async def test_failure_codes_are_explained_in_chinese_with_titles(self):
        from litman.tui.review_report_view import ReviewReportView

        async with running_app(self.root) as (app, pilot):
            self.register(app)
            db = app.database
            job = db.create_job("lib-a", "pipeline", stage="COMPLETED")
            expect = {}
            for index, code in enumerate(self.CODES):
                doi = "10.5555/failure.%d" % index
                item = db.add_job_item(job, doi, "discovery")
                db.update_item_stage(item, "FAILED", state="FAILED", error_code=code)
                expect[doi] = code
            db.update_job_state(job, "DONE", stage="COMPLETED")
            dois = list(expect)
            # 第一条在 works 里有标题（LEFT JOIN 补全），其余靠发现结果/作业条目兜底
            db.upsert_work(doi=dois[0], title="Work table title",
                           first_author_family="Smith", year=2020)
            app.last_pipeline_result = PipelineResult(
                ok=True, mode="unattended", stage="COMPLETED", library_id="lib-a",
                job_id=job,
                counts={"failed": len(expect)},
                items=[{"doi": doi, "title": "Memory title for %s" % doi,
                        "stage": "FAILED"} for doi in dois[1:]])
            app.last_discovery_result = DiscoveryResult(
                input_kind="doi_list", source_path="x",
                records=[BibRecord(doi=dois[1], title="Discovery title",
                                   confirmation_status="confirmed", tier="A")],
                confirmed=[], review=[], not_found=[])
            app.refresh_all()
            await pilot.pause()

            view = app.query_one("#pane-review-view", ReviewReportView)
            rows = view.collect_rows()
            by_doi = {(row["doi"] or "").casefold(): row for row in rows}
            self.assertEqual(len(by_doi), len(self.CODES), rows)

            for doi, code in expect.items():
                row = by_doi[doi.casefold()]
                self.assertIn(code, row["detail"], "原始错误码必须保留")
                self.assertNotEqual(row["detail"], code, "不能只把码原样贴出来")
                self.assertRegex(row["detail"], r"[\u4e00-\u9fff]", "必须是中文解释")

            self.assertEqual(by_doi[dois[0].casefold()]["title"], "Work table title")
            self.assertIn(by_doi[dois[1].casefold()]["title"],
                          ("Discovery title", "Memory title for %s" % dois[1]))

            summary = str(view.query_one("#review-summary").render())
            self.assertIn("litman.log", summary, "摘要要指路到运行日志")
            await pilot.press("q")

    async def test_forbidden_and_html_codes_match_expected_wording(self):
        from litman.tui.review_report_view import explain_with_code

        self.assertIn("反爬", explain_with_code("FORBIDDEN"))
        self.assertIn("网页", explain_with_code("HTML_NOT_PDF"))
        self.assertIn("开放获取", explain_with_code("NO_OA_CANDIDATE"))
        self.assertIn("网络连接失败", explain_with_code("TRANSPORT_ERROR"))
        self.assertIn("身份校验", explain_with_code("NEED_REVIEW"))
        self.assertIn("未记录错误码", explain_with_code(""))


if __name__ == "__main__":
    unittest.main()
