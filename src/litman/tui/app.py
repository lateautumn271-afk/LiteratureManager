"""Textual workbench shell (M1B). Bound to a portable root; no bundled backend."""

from __future__ import annotations

from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import DataTable, Footer, Header, Static, TabbedContent, TabPane

from ..db import Database, DatabaseError
from ..portable import PortableError, init_portable_root, load_config
from .acquisition_view import AcquisitionView
from .explorer import Explorer

TABS = ("pane-workbench", "pane-browse", "pane-acquire")


class LitmanApp(App):
    """Three-tab shell: 工作台 / 浏览器 / 获取."""

    CSS_PATH = "workbench.tcss"
    BINDINGS = [
        Binding("q", "quit", "退出"),
        Binding("1", "tab('pane-workbench')", "工作台"),
        Binding("2", "tab('pane-browse')", "浏览器"),
        Binding("3", "tab('pane-acquire')", "获取"),
    ]

    def __init__(self, portable_root: str | Path, **kwargs) -> None:
        super().__init__(**kwargs)
        self.portable_root = Path(portable_root) if portable_root else None
        self.database = None
        self.startup_error = None
        self.library_root = None

    # -- lifecycle ---------------------------------------------------------

    def on_mount(self) -> None:
        self.title = "LiteratureManager 工作台"
        self._open()

    def _open(self) -> None:
        if self.portable_root is None:
            self.startup_error = "未指定便携根目录"
            return
        try:
            paths = init_portable_root(self.portable_root)
            load_config(paths)
            self.database = Database(paths.root)
        except (PortableError, DatabaseError) as exc:
            self.startup_error = "%s: %s" % (getattr(exc, "code", type(exc).__name__),
                                             getattr(exc, "detail", str(exc)))
            return
        rows = self.database.list_libraries()
        if rows:
            self.library_root = rows[0]["root_path"]

    def on_unmount(self) -> None:
        if self.database is not None:
            self.database.close()
            self.database = None

    # -- layout ------------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with TabbedContent(initial="pane-workbench"):
            with TabPane("工作台", id="pane-workbench"):
                with Vertical(classes="pane"):
                    yield Static("LiteratureManager v1.0 便携工作台", classes="pane-title")
                    yield DataTable(id="summary-table", zebra_stripes=True)
                    yield Static("", id="summary-note")
                    yield Static(
                        "整理流程（必须在命令行完成，界面只显示指引）：\n"
                        "1) litman plan --kind organize --output plan.json\n"
                        "2) litman approve --plan plan.json\n"
                        "3) litman apply --plan plan.json --approval <id>\n"
                        "本界面不直接执行应用，也不会跳过审批。",
                        id="organize-guide")
            with TabPane("浏览器", id="pane-browse"):
                yield Explorer(self.library_root, id="pane-explorer")
            with TabPane("获取", id="pane-acquire"):
                yield AcquisitionView(self.database, id="pane-acquisition")
        yield Footer()

    def on_tabbed_content_tab_activated(self, event) -> None:
        if event.tabbed_content.active == "pane-workbench":
            self.refresh_summary()

    def refresh_summary(self) -> None:
        table = self.query_one("#summary-table", DataTable)
        note = self.query_one("#summary-note", Static)
        if not table.columns:
            table.add_columns("项", "值")
        table.clear()
        if self.startup_error:
            table.add_row("启动状态", "失败")
            note.update(self.startup_error)
            return
        table.add_row("便携根", str(self.portable_root))
        table.add_row("数据库", "已打开")
        try:
            libraries = self.database.list_libraries()
            table.add_row("已登记库", str(len(libraries)))
            for row in libraries:
                table.add_row("· " + row["name"], row["root_path"])
        except Exception as exc:  # noqa: BLE001
            table.add_row("读取失败", type(exc).__name__)
        note.update("离线模式：不发起网络请求，不写入文献库。")

    def action_tab(self, tab_id: str) -> None:
        self.query_one(TabbedContent).active = tab_id
