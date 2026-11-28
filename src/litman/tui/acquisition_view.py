"""页签 2：下载与校验（LM 执行阶段）。

本页只处理**已确认**的条目：先全库短路（本库已有 → `SUCCESS_EXISTING`；别的
学科库有 → `SUCCESS_COPIED`），两者都不发网络请求；确实缺失才下载、双重校验、
安全新增归档。目标库已有该 DOI 的登记文件但磁盘损坏时，一律停在一次性审批，
绝不静默覆盖。

「离线试跑」把执行链路完整走一遍但不联网：短路照做，缺的条目挂成
`QUEUED_OFFLINE`。这是第一次用新库时最安全的自检方式。

「暂停」是协作式的：只在**条目之间**生效，绝不打断正在写入的归档（那样会留下
半个文件）。暂停后剩余条目留在队列里，再点「执行队列」即从剩下的继续。

人工救援导入走的是**同一条** `import_manual_pdf` 校验路径（逐页渲染 + 文献
身份），校验不过就不许归档——界面上没有"强制入库"这种按钮。
"""

from __future__ import annotations

import threading
from pathlib import Path

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Checkbox, DataTable, Input, Label, Select, Static

from ..archive import ArchiveError, import_manual_pdf
from ..discovery import DOFE_v6 as dofe
from ..pipeline import execute_bib_records
from ..runtime_log import write_runtime_log
from ..validation import WorkTarget

TAB_TITLE = "2 下载与校验（全库短路 → 下载 → 双重校验 → 安全新增归档）"
MAX_JOBS = 50
MAX_QUEUE_ROWS = 200

COUNT_LABELS = (
    ("archived_new", "新增归档"),
    ("short_circuited_existing", "本库已有"),
    ("short_circuited_copied", "跨库复制"),
    ("queued_offline", "离线挂起"),
    ("need_approval", "待审批"),
    ("review", "待核实"),
    ("failed", "失败"),
)


class AcquisitionView(Vertical):
    """作业总表 + 待执行队列 + 人工救援导入。"""

    def __init__(self, database=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.database = database
        self.busy = False
        self._syncing = False
        self._library_ids: list = []
        self._select_options: tuple = ()
        self._pause_event = threading.Event()

    # -- compose -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(TAB_TITLE, classes="pane-title")
        with VerticalScroll(id="acquire-scroll"):
            yield Static("", id="acquire-summary", classes="note")
            with Horizontal(classes="row"):
                yield Label("目标学科库")
                yield Select([("（未登记学科库）", "")], id="acquire-library",
                             allow_blank=False)
                yield Checkbox("离线试跑（零网络请求）", id="acquire-offline", value=True)
                yield Button("刷新状态", id="acquire-refresh")
                yield Button("执行队列（短路+下载校验归档）", id="acquire-run",
                             variant="primary")
                yield Button("暂停", id="acquire-pause")

            with Vertical(classes="card"):
                yield Label("待执行队列（来自页签 1 的已确认条目）")
                yield DataTable(id="acquire-queue-table", zebra_stripes=True,
                                cursor_type="row")
                with Horizontal(classes="row"):
                    yield Button("清空队列", id="acquire-clear")

            yield Label("作业总表（离线视图）")
            yield DataTable(id="acquisition-table", zebra_stripes=True)

            with Vertical(classes="card"):
                yield Label("人工救援导入（本地 PDF + DOI + 作者姓氏，经双重校验后安全归档）")
                yield Input(id="rescue-path", placeholder="本地 PDF 路径，例如 D:\\Downloads\\paper.pdf")
                yield Input(id="rescue-doi", placeholder="DOI，例如 10.1234/abcd")
                yield Input(id="rescue-author", placeholder="第一作者姓氏，例如 Smith（归档命名必需）")
                with Horizontal(classes="row"):
                    yield Button("校验并导入", id="rescue-import", variant="success")
        yield Static("", id="acq-status", classes="status-line")

    def on_mount(self) -> None:
        self.query_one("#acquisition-table", DataTable).add_columns(
            "作业", "库", "阶段", "状态", "条目")
        self.query_one("#acquire-queue-table", DataTable).add_columns(
            "编号", "DOI", "作者", "年份", "分级", "标题")
        self.sync_from_app()
        self.apply_pipeline_busy(bool(getattr(self.app, "pipeline_busy", False)),
                                 getattr(self.app, "pipeline_busy_note", ""))

    def on_show(self) -> None:
        self.sync_from_app()

    def apply_pipeline_busy(self, busy: bool, note: str = "") -> None:
        """全局作业锁回调：有批次在跑（本页或页签 1）就置灰「执行队列」。"""
        enabled = not busy
        for selector in ("#acquire-run", "#acquire-pause"):
            try:
                self.query_one(selector, Button).disabled = not enabled
            except Exception:  # noqa: BLE001 - 尚未 compose
                continue

    # -- 状态同步 ---------------------------------------------------------

    def set_database(self, database) -> None:
        """Rebind after mount or a portable-root switch, then repaint."""
        self.database = database
        self.sync_from_app()

    def sync_from_app(self) -> None:
        app = self.app
        self.database = getattr(app, "database", None)
        self._syncing = True
        try:
            self._sync_library_select()
            self._paint_summary()
            self._paint_queue()
            self._paint_jobs()
            self._prefill_rescue()
        finally:
            self._syncing = False
        self.apply_pipeline_busy(bool(getattr(app, "pipeline_busy", False)),
                                 getattr(app, "pipeline_busy_note", ""))

    def _sync_library_select(self) -> None:
        """把学科库下拉框对齐到 app 状态。

        两个关键点（v2.0.0 死循环的根治处）：

        * 选项没变就**不调用** `set_options()`——它会重建下拉框并再投递一次
          `Changed`；
        * 程序侧赋值一律包在 `select.prevent(Select.Changed)` 里。Textual 的
          `Select.Changed` 是**异步投递**的，用 `_syncing` 布尔量根本挡不住，
          消息到达时标志早就被复位了。
        """
        app = self.app
        libraries = app.libraries() if hasattr(app, "libraries") else []
        self._library_ids = [row["id"] for row in libraries]
        select = self.query_one("#acquire-library", Select)
        if not libraries:
            options = (("（未登记学科库）", ""),)
            wanted = ""
        else:
            options = tuple((row["name"] or row["id"], row["id"]) for row in libraries)
            wanted = getattr(app, "target_library_id", None) or self._library_ids[0]
        if options != self._select_options:
            self._select_options = options
            with select.prevent(Select.Changed):
                select.set_options(options)
        if select.value != wanted:
            with select.prevent(Select.Changed):
                select.value = wanted

    def _paint_summary(self) -> None:
        app = self.app
        root = getattr(app, "portable_root", None)
        config = getattr(app, "config", None)
        mode = getattr(config, "workflow_mode", "two-stage")
        proxy = getattr(config, "proxy_url", None) or "跟随系统代理"
        queue = len(getattr(app, "pending_bib_records", []) or [])
        library = getattr(app, "target_library_id", None) or "（未选择）"
        self.query_one("#acquire-summary", Static).update(
            "便携根 %s ｜ 工作流 %s ｜ 代理 %s ｜ 目标库 %s ｜ 队列 %d 条"
            % (root, mode, proxy, library, queue))

    def _paint_queue(self) -> None:
        table = self.query_one("#acquire-queue-table", DataTable)
        table.clear()
        records = list(getattr(self.app, "pending_bib_records", []) or [])
        if not records:
            table.add_row("-", "（队列为空）", "-", "-", "-", "-")
            return
        for index, record in enumerate(records[:MAX_QUEUE_ROWS], start=1):
            table.add_row(str(index), record.doi or "-", record.first_author_family or "-",
                          str(record.year or "-"), record.tier or "-",
                          record.title or "（无题名）")
        if len(records) > MAX_QUEUE_ROWS:
            table.add_row("…", "已截断", "-", "-", "-",
                          "共 %d 条，仅显示前 %d 条" % (len(records), MAX_QUEUE_ROWS))

    def _paint_jobs(self) -> None:
        table = self.query_one("#acquisition-table", DataTable)
        table.clear()
        if self.database is None:
            table.add_row("-", "-", "数据库未打开", "-", "-")
            return
        try:
            rows = self.database._conn.execute(
                "SELECT j.id, j.library_id, j.stage, j.state, COUNT(i.id) AS items"
                " FROM jobs j LEFT JOIN job_items i ON i.job_id = j.id"
                " GROUP BY j.id ORDER BY j.id DESC LIMIT ?", (MAX_JOBS,)).fetchall()
        except Exception as exc:  # noqa: BLE001 - a broken table must not kill the TUI
            table.add_row("-", "-", "读取失败", type(exc).__name__, "-")
            return
        if not rows:
            table.add_row("-", "-", "（暂无作业）", "-", "0")
            return
        for row in rows:
            table.add_row(str(row["id"]), row["library_id"], row["stage"],
                          row["state"], str(row["items"]))

    def _prefill_rescue(self) -> None:
        app = self.app
        doi = getattr(app, "selected_review_doi", None)
        field = self.query_one("#rescue-doi", Input)
        if doi and not field.value.strip():
            field.value = doi
        author = getattr(app, "selected_review_author", "") or ""
        author_field = self.query_one("#rescue-author", Input)
        if author and not author_field.value.strip():
            author_field.value = author

    def set_status(self, message: str, ok: bool) -> None:
        widget = self.query_one("#acq-status", Static)
        widget.update(("✅ " if ok else "⚠️ ") + message)
        widget.set_class(ok, "status-ok")
        widget.set_class(not ok, "status-error")

    # -- 执行队列 ---------------------------------------------------------

    def selected_library(self) -> str | None:
        value = self.query_one("#acquire-library", Select).value
        if isinstance(value, str) and value:
            return value
        return None

    def execute_queue(self) -> bool:
        if getattr(self.app, "pipeline_busy", False):
            self.set_status(self.app.pipeline_busy_reason(), False)
            return False
        if self.busy:
            self.set_status("上一轮执行还在进行中，请稍候", False)
            return False
        library_id = self.selected_library() or self.app.target_library_id
        if not library_id:
            self.set_status("还没有可用的学科库：请先到「5 设置」登记一个", False)
            return False
        records = list(getattr(self.app, "pending_bib_records", []) or [])
        if not records:
            self.set_status("待执行队列是空的：请先在「1 引文与 DOI」确认并推送条目", False)
            return False
        offline = bool(self.query_one("#acquire-offline", Checkbox).value)
        self.app.set_target_library(library_id)
        self._pause_event.clear()
        self.busy = True
        self.app.set_pipeline_busy(True, "页签 2 执行队列")
        self.set_status("正在执行 %d 条…（短路优先，只有缺失项才联网）" % len(records), True)
        self._queue_worker(library_id, records, offline)
        return True

    def _progress_relay(self, event: dict) -> None:
        """工作线程的进度回调 → 主线程刷新状态栏（只读，不参与判定）。"""
        try:
            self.app.call_from_thread(self._on_progress, event)
        except Exception:  # noqa: BLE001 - 界面关闭中静默丢弃
            pass

    def _on_progress(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        stage = str(event.get("stage") or "")
        counts = event.get("counts") or {}
        index, total = event.get("index") or 0, event.get("total") or 0
        doi = str(event.get("doi") or "") or "-"
        if stage in ("COMPLETED", "PAUSED"):
            return  # 收尾文案由 _finish_queue 统一给，避免盖掉作业号与计数
        self.set_status(
            "执行中 [%d/%d]：%s（新增 %d · 本库已有 %d · 失败 %d）"
            % (index, total, doi, counts.get("archived_new", 0),
               counts.get("short_circuited_existing", 0), counts.get("failed", 0)), True)

    @work(thread=True, exclusive=True, group="acquire")
    def _queue_worker(self, library_id: str, records, offline: bool) -> None:
        try:
            result = execute_bib_records(
                self.app.database, self.app.paths, self.app.config, library_id, records,
                allow_network=not offline,
                mode=getattr(self.app.config, "workflow_mode", "two-stage"),
                should_stop=self._pause_event.is_set,
                on_progress=self._progress_relay)
        except Exception as exc:  # noqa: BLE001 - 单批异常只报错，不崩界面
            detail = "执行失败：%s: %s" % (type(exc).__name__, exc)
            write_runtime_log(getattr(self.app, "paths", None) or
                              getattr(self.app, "portable_root", None),
                              "ERROR", "execute_queue_failed", detail)
            self.app.call_from_thread(self._finish_queue, None, detail, offline)
            return
        self.app.call_from_thread(self._finish_queue, result, "", offline)

    def pause_queue(self) -> tuple:
        """请求在"当前条目处理完"之后停下；不会打断正在写入的归档。"""
        if not self.busy:
            message = "当前没有在执行：队列会从头开始跑，不需要暂停"
            self.set_status(message, False)
            return False, message
        self._pause_event.set()
        message = "已请求暂停：当前条目处理完就停下，剩余条目留在队列里"
        self.set_status(message, True)
        return True, message

    def _finish_queue(self, result, error: str, offline: bool) -> None:
        self.busy = False
        self.app.set_pipeline_busy(False)
        if result is None:
            self.set_status(error, False)
            return
        self.app.record_pipeline_result(result)
        counts = result.counts or {}
        parts = ["%s %d" % (label, counts.get(key, 0)) for key, label in COUNT_LABELS]
        suffix = "（离线试跑：未发起任何网络请求）" if offline else ""
        if result.stage == "PAUSED":
            done = {item.get("doi") for item in result.items if item.get("doi")}
            remaining = [r for r in (getattr(self.app, "pending_bib_records", []) or [])
                         if r.doi not in done]
            self.app.pending_bib_records = remaining
            self.sync_from_app()
            self.set_status(
                "作业 #%s 已暂停：本次处理 %d 条，剩余 %d 条（再点「执行队列」继续）%s"
                % (result.job_id, len(result.items), len(remaining), suffix), True)
            return
        self.set_status("作业 #%s 完成：%s%s" % (result.job_id, "，".join(parts), suffix), True)
        self.app.clear_pending_records()
        self.sync_from_app()

    # -- 人工救援导入 -----------------------------------------------------

    def import_rescue(self) -> tuple:
        library_id = self.selected_library() or self.app.target_library_id
        if not library_id:
            return self._fail("还没有可用的学科库：请先到「5 设置」登记一个")
        if self.app.database is None:
            return self._fail("数据库未打开")
        raw_path = self.query_one("#rescue-path", Input).value.strip().strip('"')
        if not raw_path:
            return self._fail("请填写本地 PDF 路径")
        pdf_path = Path(raw_path).expanduser()
        if not pdf_path.is_file():
            return self._fail("文件不存在：%s" % pdf_path)
        raw_doi = self.query_one("#rescue-doi", Input).value.strip()
        if not raw_doi:
            raw_doi = getattr(self.app, "selected_review_doi", None) or ""
        if not raw_doi:
            return self._fail("请填写 DOI（也可以在页签 4 选中一条待核实条目自动带入）")
        doi = dofe.tidy_doi(raw_doi)
        if not dofe.is_doi(doi):
            return self._fail("DOI 格式不正确：%s" % raw_doi)

        author = (self.query_one("#rescue-author", Input).value.strip()
                  or getattr(self.app, "selected_review_author", "") or "")
        if not author:
            return self._fail("归档需要第一作者姓氏（不允许编造作者）："
                              "请填写「第一作者姓氏」再导入")
        title = getattr(self.app, "selected_review_title", "") or None
        target = WorkTarget(doi=doi, title=title, first_author_family=author)
        try:
            archived = import_manual_pdf(self.app.database, pdf_path, target, library_id)
        except ArchiveError as exc:
            hint = "；请补填第一作者姓氏后重试" if exc.code == "E_AUTHOR_MISSING" else ""
            return self._fail("未通过双重校验，未归档：%s（%s）%s"
                              % (exc.code, exc.detail, hint))
        except Exception as exc:  # noqa: BLE001
            detail = "导入失败：%s: %s" % (type(exc).__name__, exc)
            write_runtime_log(getattr(self.app, "paths", None), "ERROR",
                              "manual_import_failed", detail)
            return self._fail(detail)
        message = "已导入并归档到 %s：%s（逐页渲染 + 文献身份双校验通过）" % (
            library_id, archived.get("rel_path"))
        self.set_status(message, True)
        self._paint_jobs()
        return True, message

    def _fail(self, message: str) -> tuple:
        self.set_status(message, False)
        return False, message

    # -- events -----------------------------------------------------------

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._syncing or event.select.id != "acquire-library":
            return
        value = event.value
        if not isinstance(value, str) or not value:
            return
        # 短路：下拉框回写自身当前值时不做事，否则会跟 app/Explorer 形成回环。
        if value == getattr(self.app, "target_library_id", None):
            return
        self.app.set_target_library(value)
        self._paint_summary()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "acquire-refresh":
            self.sync_from_app()
            self.set_status("已刷新作业状态（只读，不改动任何文件）", True)
        elif button_id == "acquire-run":
            self.execute_queue()
        elif button_id == "acquire-pause":
            self.pause_queue()
        elif button_id == "acquire-clear":
            self.app.clear_pending_records()
            self.set_status("待执行队列已清空（未执行任何操作）", True)
        elif button_id == "rescue-import":
            self.import_rescue()
