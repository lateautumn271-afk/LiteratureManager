"""V2-T3：统一 6 页签融合 TUI（全离线 Textual Pilot 测试）。

覆盖三件事：

1. **外壳**：6 页签全部挂载、`1`–`6` 依次切换、`q` 退出释放 `.litman.lock`；
   启动阶段零网络请求、零 `.doi_finder_data/`。
2. **跨页签工作流**：页签 1 离线解析（文本 DOI / 合成 PDF）→ 人工确认 → 推送 →
   页签 2 离线执行触发本库/跨库短路（零下载）→ 页签 4 汇总 + 导出报告。
3. **配置与帮助**：工作流模式、代理地址（拒绝带凭证）、DOFE 数据源开关落盘且
   不含任何环境变量明文；只读连通性检测只在用户点击时运行。

全部用例不发起任何真实外网请求：PDF 用 pymupdf 现场合成，网络检测函数被替换
成桩，启动期还额外监听了 socket 连接。
"""

import contextlib
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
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

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

from litman.archive import archive_verified  # noqa: E402
from litman.archive import planner as planner_mod  # noqa: E402
from litman.discovery import BibRecord, doi_storage  # noqa: E402
from litman.pipeline import PipelineResult  # noqa: E402
from litman.validation import WorkTarget, validate_candidate  # noqa: E402

DOI_ALPHA = "10.1234/alpha"
DOI_BETA = "10.1234/beta"
TITLE_ALPHA = "Chromatin assembly pathways in dividing cells"


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def make_pdf(path, lines, metadata=None) -> Path:
    """合成一份带文本层的 PDF（可选内嵌元数据）。"""
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 18
    if metadata:
        doc.set_metadata(metadata)
    doc.save(str(path))
    doc.close()
    return Path(path)


def _wrap(text, width):
    lines, current = [], ""
    for word in text.split():
        if len(current) + len(word) + 1 > width and current:
            lines.append(current)
            current = word
        else:
            current = ("%s %s" % (current, word)).strip()
    if current:
        lines.append(current)
    return lines


def make_reference_pdf(path, entries, heading="References") -> Path:
    """合成一份带参考文献区的 PDF（标题后必须跟着成片文献，否则定位不到）。"""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    y = 60.0
    page.insert_text((40, y), heading, fontsize=11, fontname="helv")
    y += 26
    for item in entries:
        for index, line in enumerate(_wrap(item, 90)):
            page.insert_text((40 if index == 0 else 48, y), line, fontsize=9,
                             fontname="helv")
            y += 12
        y += 4
    doc.save(str(path))
    doc.close()
    return Path(path)


REFERENCES = [
    "Abbott JR, Bell K. Alpha assembly of chromatin domains in dividing cells. "
    "J Test Biol 2019; 12: 101-110.",
    "Bianchi M. Beta signalling in the root meristem of Arabidopsis plants. "
    "Plant Test 2018; 5: 21-29.",
    "Chen W, Diaz R. Gamma phase separation of nuclear proteins in vitro. "
    "Cell Test 2020; 33: 45-58.",
    "Dubois P. Delta folding kinetics of small globular proteins. J Mol Test 2017; "
    "9: 301-312.",
    "Evans T, Frank H. Epsilon transport across lipid membranes. Biophys Test 2021; "
    "44: 7-19.",
    "Fischer L. Zeta potential measurements of colloidal suspensions. Colloid Test "
    "2016; 2: 88-96.",
    "Gupta S, Haas D. Eta pathway reconstruction in engineered strains. Metab Test "
    "2015; 11: 233-241.",
    "Hansen B. Theta rhythm analysis during slow wave sleep. Neuro Test 2014; 7: 55-63.",
]


@contextlib.asynccontextmanager
async def running_app(root):
    """挂载一个工作台；退出上下文即触发 on_unmount（释放锁）。"""
    from litman.tui.app import LitmanApp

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
        self.lib_b = self.base / "lib-b"
        self.lib_a.mkdir()
        self.lib_b.mkdir()

        # doi_storage 的绑定是进程级全局：用完必须还原，否则会污染后面的用例。
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))

        # 本机可能正跑着真实 GROBID（127.0.0.1:8070）。测试一律把它当作"未安装"，
        # 这样 `use_grobid=True` 也只会走优雅降级，既不连真实服务，结果也 100% 确定。
        grobid_patch = mock.patch("litman.discovery.pdf_grobid.is_alive",
                                  return_value=False)
        grobid_patch.start()
        self.addCleanup(grobid_patch.stop)

    # -- helpers -----------------------------------------------------------
    def alpha_pdf(self, name="alpha.pdf", doi=DOI_ALPHA, author="Smith", year=2020,
                  title=TITLE_ALPHA, directory=None) -> Path:
        target = Path(directory or self.base) / name
        return make_pdf(target, ["doi:%s" % doi, "%s Wei" % author, str(year), title])

    def seed_verified(self, app, library_id, library_root, pdf_path, *, doi, author="Smith",
                      year=2020, title=TITLE_ALPHA) -> dict:
        target = WorkTarget(doi=doi, title=title, first_author_family=author, year=year)
        outcome = validate_candidate(pdf_path, target)
        self.assertEqual(outcome.decision, "VERIFIED", outcome.as_dict())
        return archive_verified(app.database, pdf_path, outcome, target, library_id)

    def register(self, app, library_id, name, path):
        ok, message = app.register_library(library_id, name, str(path))
        self.assertTrue(ok, message)

    def assert_no_hidden_dofe_dir(self):
        self.assertFalse((self.root / ".doi_finder_data").exists())
        self.assertFalse((SOURCE / ".doi_finder_data").exists())
        self.assertEqual([p for p in self.base.rglob(".doi_finder_data")], [])


# --------------------------------------------------------------------------- #
# 1. 外壳：6 页签、快捷键、启动零网络、退出释放锁
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class SixTabShellTests(_Base):
    async def test_six_tabs_mount_with_v2_titles(self):
        from textual.widgets import TabPane, TabbedContent
        from litman.tui.app import TABS, TAB_TITLES

        async with running_app(self.root) as (app, pilot):
            self.assertIsNone(app.startup_error, app.startup_error)
            self.assertEqual(len(TABS), 6)
            panes = [app.query_one("#%s" % tab_id, TabPane) for tab_id in TABS]
            self.assertEqual([pane.id for pane in panes], list(TABS))
            content = app.query_one(TabbedContent)
            for index, (tab_id, title) in enumerate(zip(TABS, TAB_TITLES)):
                self.assertEqual(content.get_tab(tab_id).label_text, title)
                self.assertTrue(title.startswith(str(index + 1)), title)
            self.assertIn("v2.4", app.TITLE)
            self.assertEqual(content.active, "pane-discover")
            await pilot.press("q")

    async def test_number_keys_switch_tabs_in_order(self):
        from textual.widgets import TabbedContent
        from litman.tui.app import TABS

        async with running_app(self.root) as (app, pilot):
            tabs = app.query_one(TabbedContent)
            for key, expected in zip("123456", TABS):
                await pilot.press(key)
                await pilot.pause()
                self.assertEqual(tabs.active, expected, "key %s" % key)
            # action_tab 也要认同一套 ID，未知 ID 直接忽略而不是崩
            app.action_tab("pane-review")
            await pilot.pause()
            self.assertEqual(tabs.active, "pane-review")
            app.action_tab("pane-does-not-exist")
            await pilot.pause()
            self.assertEqual(tabs.active, "pane-review")
            await pilot.press("q")

    async def test_on_mount_is_fully_offline(self):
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
                mock.patch("litman.discovery.health.detect_grobid_status",
                           side_effect=AssertionError("on_mount 不得探测 GROBID")):
            async with running_app(self.root) as (app, pilot):
                self.assertIsNone(app.startup_error, app.startup_error)
                await pilot.press("q")
        self.assertEqual(attempts, [], "on_mount 阶段不允许任何网络请求")

    async def test_on_mount_creates_no_hidden_dofe_dir(self):
        async with running_app(self.root) as (app, pilot):
            for name in ("config", "data", "cache", "logs", "reports", "backups", "temp"):
                self.assertTrue((self.root / name).is_dir(), name)
            self.assertTrue((self.root / "config").is_dir())
            self.assertTrue(doi_storage.is_bound(), "DOFE 存储必须收编到便携根")
            self.assertEqual(
                os.path.normcase(os.path.abspath(str(doi_storage.portable_root()))),
                os.path.normcase(os.path.abspath(str(self.root))))
            self.assert_no_hidden_dofe_dir()
            await pilot.press("q")

    async def test_unmount_releases_lock(self):
        lock = self.root / "data" / ".litman.lock"
        async with running_app(self.root) as (app, pilot):
            self.assertTrue(lock.exists(), "运行时必须持有锁")
            await pilot.press("q")
        self.assertFalse(lock.exists(), "退出必须释放 .litman.lock")
        self.assertIsNone(app.database)

    async def test_default_root_is_exe_side_not_appdata(self):
        from litman.portable import default_portable_root
        from litman.tui.app import LitmanApp

        app = LitmanApp()          # 只解析路径，不 on_mount，所以不会建目录
        self.assertEqual(app.portable_root, default_portable_root())
        self.assertNotIn("AppData", str(app.portable_root))
        self.assertNotIn("APPDATA", str(app.portable_root))

    async def test_root_switch_keeps_state_consistent(self):
        other = self.base / "other-portable"
        async with running_app(self.root) as (app, pilot):
            ok, message = app.switch_portable_root(str(other))
            await pilot.pause()
            self.assertTrue(ok, message)
            for name in ("config", "data", "cache", "logs", "reports", "backups", "temp"):
                self.assertTrue((other / name).is_dir(), name)
            self.assertFalse((self.root / "data" / ".litman.lock").exists())
            self.assertIsNotNone(app.database)
            app.refresh_all()
            await pilot.press("q")


# --------------------------------------------------------------------------- #
# 2. 页签 1：离线解析 → 人工确认 → 推送
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class DiscoveryTabTests(_Base):
    async def test_offline_preview_of_pasted_doi_list(self):
        from textual.widgets import TextArea

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-text-area", TextArea).text = (
                "%s\nhttps://doi.org/%s\n" % (DOI_ALPHA, DOI_BETA))
            self.assertTrue(view.run_offline())
            self.assertEqual(view.result.input_kind, "doi_list")
            self.assertEqual([r.doi for r in view.result.confirmed], [DOI_ALPHA, DOI_BETA])
            self.assertEqual(view.query_one("#discover-table").row_count, 2)
            summary = str(view.query_one("#discover-summary").render())
            self.assertIn("已确认 2", summary)
            self.assertIs(app.last_discovery_result, view.result)
            self.assert_no_hidden_dofe_dir()
            await pilot.press("q")

    @unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
    async def test_offline_preview_of_pdf_references(self):
        from textual.widgets import Checkbox, Input

        pdf = make_reference_pdf(self.base / "paper.pdf", REFERENCES)
        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-path-input", Input).value = str(pdf)
            # GROBID 复选框默认勾选；这里显式关掉，锁定"纯内置解析器"这条基线。
            view.query_one("#discover-grobid", Checkbox).value = False
            self.assertTrue(view.run_offline())
            self.assertEqual(view.result.input_kind, "pdf")
            self.assertEqual(len(view.result.records), 8)
            self.assertEqual(len(view.result.review), 8, "离线不用 GROBID，全部留待人工")
            self.assertEqual(set(view.result.tier_counts), {"A", "B", "C"})
            summary = str(view.query_one("#discover-summary").render())
            self.assertIn("待核实 8", summary)
            self.assertIn("未用 GROBID", summary)
            await pilot.press("q")

    async def test_pasted_text_is_written_under_portable_temp(self):
        from textual.widgets import TextArea

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-text-area", TextArea).text = "%s\n" % DOI_ALPHA
            self.assertTrue(view.run_offline())
            written = list((self.root / "temp").rglob("pasted-*.txt"))
            self.assertEqual(len(written), 1)
            self.assertEqual(written[0].read_text(encoding="utf-8").strip(), DOI_ALPHA)
            self.assert_no_hidden_dofe_dir()
            await pilot.press("q")

    @unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
    async def test_confirm_selected_upgrades_review_to_human(self):
        from textual.widgets import Input

        pdf = make_reference_pdf(self.base / "paper.pdf", REFERENCES)
        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-path-input", Input).value = str(pdf)
            self.assertTrue(view.run_offline())
            view.query_one("#discover-table").move_cursor(row=0)
            self.assertEqual(view.current_record().confirmation_status, "review")

            self.assertFalse(view.confirm_selected()[0], "没有 DOI 时不能确认")
            view.query_one("#discover-doi-input", Input).value = DOI_ALPHA
            ok, message = view.confirm_selected()
            self.assertTrue(ok, message)
            record = view.current_record()
            self.assertEqual(record.confirmation_status, "confirmed")
            self.assertEqual(record.decided_by, "human")
            self.assertEqual(record.tier, "B")
            self.assertEqual(record.doi, DOI_ALPHA)
            self.assertEqual(len(view.result.confirmed), 1)
            self.assertEqual(len(view.result.review), 7)
            self.assertEqual(len(app.last_discovery_result.confirmed), 1)
            await pilot.press("q")

    async def test_confirm_rejects_malformed_doi(self):
        from textual.widgets import Input

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            pdf = make_reference_pdf(self.base / "paper.pdf", REFERENCES)
            view.query_one("#discover-path-input", Input).value = str(pdf)
            self.assertTrue(view.run_offline())
            view.query_one("#discover-table").move_cursor(row=0)
            view.query_one("#discover-doi-input", Input).value = "not-a-doi"
            ok, message = view.confirm_selected()
            self.assertFalse(ok)
            self.assertIn("DOI 格式不正确", message)
            await pilot.press("q")

    async def test_push_confirmed_moves_to_acquisition_queue(self):
        from textual.widgets import TabbedContent, TextArea

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-text-area", TextArea).text = "%s\n%s\n" % (
                DOI_ALPHA, DOI_BETA)
            self.assertTrue(view.run_offline())
            ok, message = view.push_confirmed()
            self.assertTrue(ok, message)
            self.assertEqual([r.doi for r in app.pending_bib_records],
                             [DOI_ALPHA, DOI_BETA])
            self.assertEqual(app.query_one(TabbedContent).active, "pane-acquire")
            self.assertEqual(
                app.query_one("#acquire-queue-table").row_count, 2)
            summary = str(app.query_one("#acquire-summary").render())
            self.assertIn("队列 2 条", summary)
            await pilot.press("q")

    async def test_push_dedupes_and_skips_entries_without_doi(self):
        from textual.widgets import TextArea

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-text-area", TextArea).text = "%s\n" % DOI_ALPHA
            self.assertTrue(view.run_offline())
            view.push_confirmed()
            added, skipped = app.push_confirmed_records(view.result.confirmed)
            self.assertEqual(added, 0, "同一 DOI 不得重复入队")
            self.assertEqual(skipped, 1)
            self.assertEqual(len(app.pending_bib_records), 1)

            from litman.discovery import BibRecord
            no_doi = BibRecord(title="没有 DOI 的条目", confirmation_status="confirmed")
            added, skipped = app.push_confirmed_records([no_doi])
            self.assertEqual((added, skipped), (0, 1))
            await pilot.press("q")

    async def test_push_without_confirmed_reports_instead_of_pushing(self):
        from textual.widgets import Input

        pdf = make_reference_pdf(self.base / "paper.pdf", REFERENCES)
        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-path-input", Input).value = str(pdf)
            self.assertTrue(view.run_offline())
            ok, message = view.push_confirmed()
            self.assertFalse(ok)
            self.assertIn("没有已确认", message)
            self.assertEqual(app.pending_bib_records, [])
            await pilot.press("q")

    async def test_unattended_button_hints_in_two_stage_mode(self):
        from textual.widgets import TextArea

        async with running_app(self.root) as (app, pilot):
            self.assertEqual(app.config.workflow_mode, "two-stage")
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-text-area", TextArea).text = "%s\n" % DOI_ALPHA
            self.assertTrue(view.run_offline())
            ok, message = view.run_unattended()
            self.assertFalse(ok)
            self.assertIn("两段式", message)
            self.assertIn("5 设置", message)
            self.assertEqual(view.query_one("#discover-table").row_count, 1,
                             "点击后仍停留在原结果，不发起任何下载")
            await pilot.press("q")

    async def test_missing_input_reports_instead_of_raising(self):
        from textual.widgets import Input

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-discovery-view")
            self.assertFalse(view.run_offline())
            self.assertIn("请填写", str(view.query_one("#discover-status").render()))
            view.query_one("#discover-path-input", Input).value = str(self.base / "nope.pdf")
            self.assertFalse(view.run_offline())
            self.assertIn("文件不存在", str(view.query_one("#discover-status").render()))
            await pilot.press("q")


# --------------------------------------------------------------------------- #
# 3. 页签 2：离线执行 → 本库/跨库短路 → 人工救援导入
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class AcquisitionTabTests(_Base):
    def _push_one(self, app, doi=DOI_ALPHA):
        from litman.discovery import BibRecord

        record = BibRecord(doi=doi, title=TITLE_ALPHA, first_author_family="Smith",
                           authors=("Smith, Wei",), year=2020,
                           confirmation_status="confirmed", decided_by="auto",
                           source="crossref", tier="A")
        app.push_confirmed_records([record])

    async def test_offline_queue_short_circuits_existing_library(self):
        pdf = self.alpha_pdf()
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            archived = self.seed_verified(app, "lib-a", self.lib_a, pdf, doi=DOI_ALPHA)
            before = (self.lib_a / archived["rel_path"]).read_bytes()

            self._push_one(app)
            view = app.query_one("#pane-acquisition")
            self.assertTrue(view.execute_queue())
            await app.workers.wait_for_complete()
            await pilot.pause()

            counts = app.last_pipeline_result.counts
            self.assertEqual(counts["short_circuited_existing"], 1)
            self.assertEqual(counts["archived_new"], 0)
            self.assertEqual(counts["queued_offline"], 0)
            self.assertEqual(app.last_pipeline_result.items[0]["stage"],
                             "SUCCESS_EXISTING")
            self.assertEqual((self.lib_a / archived["rel_path"]).read_bytes(), before)
            status = str(app.query_one("#acq-status").render())
            self.assertIn("本库已有 1", status)
            self.assertIn("离线试跑", status)
            self.assertEqual(app.pending_bib_records, [], "执行完队列应清空")
            await pilot.press("q")

    async def test_offline_queue_copies_across_libraries(self):
        pdf = self.alpha_pdf(name="donor.pdf")
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            self.register(app, "lib-b", "B", self.lib_b)
            archived = self.seed_verified(app, "lib-b", self.lib_b, pdf, doi=DOI_ALPHA)
            source = self.lib_b / archived["rel_path"]
            before = source.read_bytes()

            app.set_target_library("lib-a")
            self._push_one(app)
            view = app.query_one("#pane-acquisition")
            self.assertTrue(view.execute_queue())
            await app.workers.wait_for_complete()
            await pilot.pause()

            counts = app.last_pipeline_result.counts
            self.assertEqual(counts["short_circuited_copied"], 1)
            self.assertEqual(app.last_pipeline_result.items[0]["stage"], "SUCCESS_COPIED")
            self.assertEqual(source.read_bytes(), before, "源库文件必须只读不动")
            self.assertEqual(len(list(self.lib_a.rglob("*.pdf"))), 1)
            await pilot.press("q")

    async def test_offline_queue_queues_missing_without_network(self):
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            self._push_one(app, DOI_BETA)
            view = app.query_one("#pane-acquisition")
            self.assertTrue(view.execute_queue())
            await app.workers.wait_for_complete()
            await pilot.pause()

            counts = app.last_pipeline_result.counts
            self.assertEqual(counts["queued_offline"], 1)
            self.assertEqual(app.last_pipeline_result.items[0]["stage"], "QUEUED_OFFLINE")
            self.assertEqual(list(self.lib_a.rglob("*.pdf")), [])
            await pilot.press("q")

    async def test_execute_requires_library_and_queue(self):
        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-acquisition")
            self.assertFalse(view.execute_queue(), "没有学科库时不能执行")
            self.assertIn("学科库", str(app.query_one("#acq-status").render()))

            self.register(app, "lib-a", "A", self.lib_a)
            await pilot.pause()
            self.assertFalse(view.execute_queue(), "空队列不应创建作业")
            self.assertIn("队列是空的", str(app.query_one("#acq-status").render()))
            await pilot.press("q")

    async def test_job_table_lists_finished_job(self):
        pdf = self.alpha_pdf()
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            self.seed_verified(app, "lib-a", self.lib_a, pdf, doi=DOI_ALPHA)
            self._push_one(app)
            view = app.query_one("#pane-acquisition")
            view.execute_queue()
            await app.workers.wait_for_complete()
            await pilot.pause()

            table = app.query_one("#acquisition-table")
            self.assertEqual(table.row_count, 1)
            row = table.get_row_at(0)
            self.assertEqual(str(row[0]), str(app.last_pipeline_result.job_id))
            self.assertEqual(str(row[1]), "lib-a")
            self.assertEqual(str(row[3]), "DONE")
            self.assertEqual(str(row[4]), "1")
            await pilot.press("q")

    async def test_pause_hook_stops_between_entries(self):
        """协作式暂停：只在条目之间停，未处理的条数记进 remaining。"""
        from litman.pipeline import execute_bib_records

        pdf = self.alpha_pdf()
        record = BibRecord(doi=DOI_ALPHA, title=TITLE_ALPHA, first_author_family="Smith",
                           year=2020, confirmation_status="confirmed", tier="A")
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            self.seed_verified(app, "lib-a", self.lib_a, pdf, doi=DOI_ALPHA)
            result = execute_bib_records(app.database, app.paths, app.config, "lib-a",
                                         [record, record],
                                         allow_network=False, should_stop=lambda: True)
            self.assertEqual(result.stage, "PAUSED")
            self.assertEqual(result.items, [])
            self.assertEqual(result.counts["remaining"], 2)
            self.assertEqual(result.counts["total"], 0)
            paused_job = app.database._conn.execute(
                "SELECT state FROM jobs WHERE id = ?", (result.job_id,)).fetchone()
            self.assertEqual(paused_job["state"], "PAUSED")
            await pilot.press("q")

    async def test_paused_batch_keeps_remaining_records_in_queue(self):
        """暂停后剩余条目留在队列里；再点执行即从剩下的继续。"""
        pdf = self.alpha_pdf()
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            self.seed_verified(app, "lib-a", self.lib_a, pdf, doi=DOI_ALPHA)
            self._push_one(app, DOI_ALPHA)
            self._push_one(app, DOI_BETA)
            self.assertEqual(len(app.pending_bib_records), 2)

            stub = PipelineResult(ok=True, mode="two-stage", stage="PAUSED",
                                  library_id="lib-a", job_id=1,
                                  counts={"remaining": 1, "total": 0},
                                  items=[{"doi": DOI_ALPHA, "stage": "SUCCESS_EXISTING"}])
            view = app.query_one("#pane-acquisition")
            with mock.patch("litman.tui.acquisition_view.execute_bib_records",
                            return_value=stub):
                view.execute_queue()
                await app.workers.wait_for_complete()
                await pilot.pause()

            self.assertEqual([r.doi for r in app.pending_bib_records], [DOI_BETA],
                             "已处理的条目要出队，剩下的必须留着")
            status = str(app.query_one("#acq-status").render())
            self.assertIn("已暂停", status)
            self.assertIn("剩余 1 条", status)

            # 再点一次执行队列 → 剩下的那条走离线短路
            view.execute_queue()
            await app.workers.wait_for_complete()
            await pilot.pause()
            self.assertEqual(app.last_pipeline_result.stage, "COMPLETED")
            self.assertEqual(app.pending_bib_records, [])
            await pilot.press("q")

    async def test_pause_when_idle_reports_instead_of_blocking(self):
        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-acquisition")
            ok, message = view.pause_queue()
            self.assertFalse(ok)
            self.assertIn("当前没有在执行", message)
            await pilot.press("q")

    async def test_manual_rescue_archives_verified_pdf(self):
        from textual.widgets import Input

        rescue_pdf = self.alpha_pdf(name="downloaded.pdf")
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            view = app.query_one("#pane-acquisition")
            view.query_one("#rescue-path", Input).value = str(rescue_pdf)
            view.query_one("#rescue-doi", Input).value = DOI_ALPHA
            view.query_one("#rescue-author", Input).value = "Smith"
            ok, message = view.import_rescue()
            self.assertTrue(ok, message)
            self.assertIn("双校验通过", message)
            archived = list(self.lib_a.rglob("*.pdf"))
            self.assertEqual(len(archived), 1)
            self.assertEqual(archived[0].parent.name, "Sm")
            await pilot.press("q")

    async def test_manual_rescue_rejects_mismatched_doi(self):
        from textual.widgets import Input

        rescue_pdf = self.alpha_pdf(name="wrong.pdf")
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            view = app.query_one("#pane-acquisition")
            view.query_one("#rescue-path", Input).value = str(rescue_pdf)
            view.query_one("#rescue-doi", Input).value = DOI_BETA
            view.query_one("#rescue-author", Input).value = "Smith"
            ok, message = view.import_rescue()
            self.assertFalse(ok)
            self.assertIn("未通过双重校验", message)
            self.assertEqual(list(self.lib_a.rglob("*.pdf")), [],
                             "校验不过绝不允许落入目标库")
            await pilot.press("q")

    async def test_manual_rescue_requires_author_and_never_invents_one(self):
        from textual.widgets import Input

        rescue_pdf = self.alpha_pdf(name="noauthor.pdf")
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            view = app.query_one("#pane-acquisition")
            view.query_one("#rescue-path", Input).value = str(rescue_pdf)
            view.query_one("#rescue-doi", Input).value = DOI_ALPHA
            ok, message = view.import_rescue()
            self.assertFalse(ok)
            self.assertIn("第一作者姓氏", message)
            self.assertEqual(list(self.lib_a.rglob("*.pdf")), [],
                             "缺作者时不得归档，也不得编造作者")
            await pilot.press("q")

    async def test_manual_rescue_reports_missing_file(self):
        from textual.widgets import Input

        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            view = app.query_one("#pane-acquisition")
            view.query_one("#rescue-path", Input).value = str(self.base / "nope.pdf")
            view.query_one("#rescue-doi", Input).value = DOI_ALPHA
            view.query_one("#rescue-author", Input).value = "Smith"
            ok, message = view.import_rescue()
            self.assertFalse(ok)
            self.assertIn("文件不存在", message)
            await pilot.press("q")


# --------------------------------------------------------------------------- #
# 4. 页签 4：待核实汇总、审批提示、报告导出
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class ReviewReportTabTests(_Base):
    async def test_rows_cover_discovery_and_pipeline(self):
        from textual.widgets import Input

        pdf = make_reference_pdf(self.base / "paper.pdf", REFERENCES)
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            view = app.query_one("#pane-discovery-view")
            view.query_one("#discover-path-input", Input).value = str(pdf)
            self.assertTrue(view.run_offline())

            # 执行阶段留一条 NEED_REVIEW（缺作者）与一条 FAILED，验证汇总不丢条目。
            job_id = app.database.create_job("lib-a", "pipeline")
            review_item = app.database.add_job_item(job_id, DOI_BETA, "discovery")
            app.database.update_item_stage(review_item, "NEED_REVIEW",
                                           error_code="E_AUTHOR_MISSING")
            failed_item = app.database.add_job_item(job_id, "10.1234/gamma", "discovery")
            app.database.update_item_stage(failed_item, "FAILED", state="FAILED",
                                           error_code="NO_CANDIDATE")
            app.database.update_job_state(job_id, "DONE")

            review = app.query_one("#pane-review-view")
            review.sync_from_app()
            rows = review.collect_rows()
            sources = {row["source"] for row in rows}
            self.assertTrue(any("DOFE" in source for source in sources))
            self.assertTrue(any("LM 执行" in source for source in sources))
            summary = str(review.query_one("#review-summary").render())
            self.assertIn("待核实汇总", summary)
            self.assertIn("最近作业", summary)
            await pilot.press("q")

    async def test_pending_plan_shows_digest_and_approval_command(self):
        candidate = self.lib_a / ".staging" / "approvals" / "candidate.pdf"
        candidate.parent.mkdir(parents=True, exist_ok=True)
        candidate.write_bytes(make_pdf(self.base / "c.pdf",
                                       ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020",
                                        TITLE_ALPHA]).read_bytes())
        old = make_pdf(self.lib_a / "damaged.pdf",
                       ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020", "Damaged copy"])

        from litman.validation.pdf_tech import sha256_of

        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            plan = planner_mod.build_plan(app.database, "lib-a", "replace", [{
                "op_type": "REPLACE",
                "source_path": str(candidate),
                "target_path": str(old),
                "expected_source_sha256": sha256_of(candidate),
                "expected_target_sha256": sha256_of(old),
                "work_doi": DOI_ALPHA,
            }])
            app.record_pipeline_result(PipelineResult(
                ok=True, mode="two-stage", stage="COMPLETED", library_id="lib-a",
                job_id=None, pending_approval_plans=[{
                    "doi": DOI_ALPHA, "library_id": "lib-a",
                    "old_rel_path": "damaged.pdf",
                    "plan_sha256": plan["plan_sha256"], "plan": plan,
                    "candidate_pdf": str(candidate),
                }]))
            await pilot.pause()

            view = app.query_one("#pane-review-view")
            view.sync_from_app()
            body = str(view.query_one("#review-approvals").render())
            self.assertIn(plan["plan_sha256"], body)
            self.assertIn("litman approve", body)
            self.assertIn("litman apply", body)
            self.assertNotIn("直接覆盖", body)

            plan_file = (self.root / "reports" / "pending-plans"
                         / ("plan-%s.json" % plan["plan_sha256"][:12]))
            self.assertTrue(plan_file.is_file(), "待审批计划必须落成可 approve 的文件")
            payload = json.loads(plan_file.read_text(encoding="utf-8"))
            self.assertEqual(payload["plan_sha256"], plan["plan_sha256"])
            self.assertEqual(list(self.lib_a.glob("*.pdf")), [old],
                             "展示待审批计划不得改动目标库")
            await pilot.press("q")

    async def test_export_doi_list_writes_reports(self):
        pdf = self.alpha_pdf()
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            self.seed_verified(app, "lib-a", self.lib_a, pdf, doi=DOI_ALPHA)
            from litman.discovery import BibRecord
            app.push_confirmed_records([BibRecord(doi=DOI_ALPHA, title=TITLE_ALPHA,
                                                 confirmation_status="confirmed", tier="A")])
            view = app.query_one("#pane-acquisition")
            view.execute_queue()
            await app.workers.wait_for_complete()
            await pilot.pause()

            review = app.query_one("#pane-review-view")
            ok, message = review.export_doi_list()
            self.assertTrue(ok, message)
            job_id = app.last_pipeline_result.job_id
            out_dir = self.root / "reports" / ("job-%d-dois" % job_id)
            success = (out_dir / "success_dois.txt").read_text(encoding="utf-8")
            self.assertEqual(success.strip().splitlines(), [DOI_ALPHA])
            self.assertTrue((out_dir / "failed_dois.txt").is_file())
            self.assertTrue((out_dir / "review_dois.txt").is_file())
            self.assertIn(str(out_dir), str(review.query_one("#review-status").render()))
            await pilot.press("q")

    async def test_export_full_report_writes_csv_and_json(self):
        pdf = self.alpha_pdf()
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            self.seed_verified(app, "lib-a", self.lib_a, pdf, doi=DOI_ALPHA)
            from litman.discovery import BibRecord
            app.push_confirmed_records([BibRecord(doi=DOI_ALPHA, title=TITLE_ALPHA,
                                                 confirmation_status="confirmed", tier="A")])
            app.query_one("#pane-acquisition").execute_queue()
            await app.workers.wait_for_complete()
            await pilot.pause()

            review = app.query_one("#pane-review-view")
            ok, message = review.export_full_report()
            self.assertTrue(ok, message)
            job_id = app.last_pipeline_result.job_id
            csv_path = self.root / "reports" / ("job-%d.csv" % job_id)
            json_path = self.root / "reports" / ("job-%d.json" % job_id)
            self.assertTrue(csv_path.is_file())
            self.assertTrue(json_path.is_file())
            self.assertIn(DOI_ALPHA, csv_path.read_text(encoding="utf-8"))
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["items"][0]["doi"], DOI_ALPHA)
            self.assertEqual(payload["items"][0]["state"], "SUCCESS")
            await pilot.press("q")

    async def test_export_without_job_reports_instead_of_crashing(self):
        async with running_app(self.root) as (app, pilot):
            review = app.query_one("#pane-review-view")
            ok, message = review.export_doi_list()
            self.assertFalse(ok)
            self.assertIn("还没有可导出的作业", message)
            self.assertFalse(review.export_full_report()[0])
            await pilot.press("q")


# --------------------------------------------------------------------------- #
# 5. 页签 5：工作流模式、代理、DOFE 数据源、只读网络检测
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class SettingsTabTests(_Base):
    def read_settings(self):
        target = self.root / "config" / "settings.json"
        if not target.is_file():
            return {}
        return json.loads(target.read_text(encoding="utf-8"))

    async def test_workflow_mode_and_proxy_persist(self):
        from textual.widgets import Input, Select

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-settings-view")
            view.query_one("#workflow-mode-select", Select).value = "unattended"
            view.query_one("#proxy-url-input", Input).value = "http://127.0.0.1:7890"
            ok, message = view.apply_settings()
            self.assertTrue(ok, message)
            payload = self.read_settings()
            self.assertEqual(payload["workflow_mode"], "unattended")
            self.assertEqual(payload["proxy_url"], "http://127.0.0.1:7890")
            self.assertEqual(app.config.workflow_mode, "unattended")
            self.assertEqual(app.config.proxy_url, "http://127.0.0.1:7890")
            await pilot.press("q")

    async def test_blank_proxy_means_follow_system(self):
        from textual.widgets import Input

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-settings-view")
            view.query_one("#proxy-url-input", Input).value = ""
            ok, message = view.apply_settings()
            self.assertTrue(ok, message)
            self.assertIsNone(self.read_settings().get("proxy_url"))
            await pilot.press("q")

    async def test_proxy_with_credentials_is_rejected(self):
        from textual.widgets import Input

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-settings-view")
            view.query_one("#proxy-url-input", Input).value = "http://u:p@127.0.0.1:7890"
            ok, message = view.apply_settings()
            self.assertFalse(ok)
            self.assertIn("E_CONFIG_PROXY_SECRET", message)
            self.assertIsNone(self.read_settings().get("proxy_url"),
                              "被拒绝的代理不得落盘")
            await pilot.press("q")

    async def test_dofe_sources_persist_without_secrets(self):
        from textual.widgets import Checkbox

        sentinel = "SECRET-SENTINEL-9F3A2B71"
        async with running_app(self.root) as (app, pilot):
            with mock.patch.dict(os.environ, {"DOFE_S2_KEY": sentinel}):
                view = app.query_one("#pane-settings-view")
                view.query_one("#dofe-europepmc", Checkbox).value = False
                view.query_one("#dofe-openalex", Checkbox).value = True
                view.query_one("#dofe-semantic-scholar", Checkbox).value = False
                view.query_one("#dofe-llm", Checkbox).value = True
                ok, message = view.save_dofe_sources()
                self.assertTrue(ok, message)

            target = self.root / "config" / "dofe_settings.json"
            self.assertTrue(target.is_file())
            payload = json.loads(target.read_text(encoding="utf-8"))
            self.assertFalse(payload["use_europepmc"])
            self.assertTrue(payload["use_openalex"])
            self.assertFalse(payload["use_semantic_scholar"])
            self.assertTrue(payload["use_llm"])
            text = target.read_text(encoding="utf-8")
            self.assertNotIn(sentinel, text, "任何环境变量明文都不许落盘")
            for key in payload:
                self.assertNotRegex(key.lower(), r"(api_key|token|secret|password)")
            await pilot.press("q")

    async def test_network_check_is_not_run_on_mount(self):
        from textual.widgets import Static

        with mock.patch("litman.tui.settings_view.collect_status") as probe:
            async with running_app(self.root) as (app, pilot):
                self.assertEqual(probe.call_count, 0, "挂载阶段不得做任何网络探测")
                self.assertEqual(str(app.query_one("#network-status", Static).render()), "")
                await pilot.press("q")
        self.assertEqual(probe.call_count, 0)

    async def test_network_check_runs_only_on_demand(self):
        from textual.widgets import Static

        canned = {"grobid": {"available": False, "detail": "未检测到 GROBID（桩）",
                             "base": "http://127.0.0.1:8070"},
                  "dofe_env": {"llm_cmd_configured": False, "llm_cmd_program": "",
                               "s2_key_configured": False}}
        with mock.patch("litman.tui.settings_view.collect_status",
                        return_value=canned) as probe:
            async with running_app(self.root) as (app, pilot):
                view = app.query_one("#pane-settings-view")
                self.assertTrue(view.check_network())
                await app.workers.wait_for_complete()
                await pilot.pause()
                self.assertEqual(probe.call_count, 1)
                body = str(app.query_one("#network-status", Static).render())
                self.assertIn("GROBID", body)
                self.assertIn("桩", body)
                self.assertIn("代理：未填写", body)
                await pilot.press("q")

    async def test_network_check_flags_malformed_proxy(self):
        from textual.widgets import Input, Static

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-settings-view")
            view.query_one("#proxy-url-input", Input).value = "socks5://127.0.0.1:7890"
            view.check_network()
            await app.workers.wait_for_complete()
            await pilot.pause()
            body = str(app.query_one("#network-status", Static).render())
            self.assertIn("E_CONFIG_PROXY", body)
            self.assertIn("语法不合法", body)
            await pilot.press("q")

    async def test_settings_persist_do_not_store_secrets(self):
        from textual.widgets import Input

        async with running_app(self.root) as (app, pilot):
            view = app.query_one("#pane-settings-view")
            view.query_one("#proxy-url-input", Input).value = "http://127.0.0.1:7890"
            ok, message = view.apply_settings()
            self.assertTrue(ok, message)
            payload = self.read_settings()
            from litman.portable import find_sensitive
            self.assertEqual(find_sensitive(payload), [])
            await pilot.press("q")

    async def test_library_registration_flows_into_tabs(self):
        async with running_app(self.root) as (app, pilot):
            self.register(app, "lib-a", "A", self.lib_a)
            await pilot.pause()
            self.assertEqual(app.target_library_id, "lib-a")
            self.assertEqual(Path(app.library_root), self.lib_a)
            explorer = app.query_one("#pane-explorer")
            self.assertEqual(Path(explorer.library_path), self.lib_a)
            summary = str(app.query_one("#library-summary").render())
            self.assertIn(self.lib_a.name, summary)
            self.assertIn("two-stage", summary)
            await pilot.press("q")


# --------------------------------------------------------------------------- #
# 6. 页签 6：帮助内容
# --------------------------------------------------------------------------- #
@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class HelpTabTests(_Base):
    async def test_help_covers_v2_topics(self):
        from textual.widgets import Static
        from litman.tui.help_view import HELP_TEXT

        async with running_app(self.root) as (app, pilot):
            await pilot.press("6")
            await pilot.pause()
            widget = app.query_one("#help-text", Static)
            body = str(getattr(widget, "content", "")) + str(widget.render())
            for topic in ("3 步快速上手", "DOFE", "两段式", "无人值守", "Mihomo",
                          "代理", "GROBID", "同步到便携目录", "审批门禁",
                          "1  引文与 DOI", "2  下载与校验", "3  文献库",
                          "4  待核实与报告", "5  设置", "6  帮助",
                          "config/", "temp/", "q  退出"):
                self.assertIn(topic, body, topic)
            self.assertTrue(body.startswith(HELP_TEXT.splitlines()[0]))
            await pilot.press("q")

    async def test_help_explains_approval_gate(self):
        from litman.tui.help_view import HELP_TEXT

        for line in ("litman approve", "litman apply", "plan_sha256",
                     "NEED_APPROVAL", "30 分钟过期"):
            self.assertIn(line, HELP_TEXT, line)


if __name__ == "__main__":
    unittest.main()
