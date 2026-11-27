"""Textual workbench shell: 5 tabs, portable-root aware, no bundled backend."""

from __future__ import annotations

from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import DataTable, Footer, Header, Static, TabbedContent, TabPane

from ..db import Database, DatabaseError
from ..portable import (
    PortableConfig, PortableError, init_portable_root, load_config, save_config,
)
from .acquisition_view import AcquisitionView
from .explorer import Explorer
from .help_view import HelpView
from .settings_view import SettingsView

TABS = ("pane-workbench", "pane-browse", "pane-acquire", "pane-settings", "pane-help")


class LitmanApp(App):
    """工作台 / 浏览器 / 获取 / 设置 / 帮助."""

    CSS_PATH = "workbench.tcss"
    TITLE = "LiteratureManager 工作台"

    BINDINGS = [
        Binding("q", "quit", "退出"),
        Binding("1", "tab('pane-workbench')", "工作台"),
        Binding("2", "tab('pane-browse')", "浏览器"),
        Binding("3", "tab('pane-acquire')", "获取"),
        Binding("4", "tab('pane-settings')", "设置"),
        Binding("5", "tab('pane-help')", "帮助"),
    ]

    def __init__(self, portable_root: str | Path | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        if portable_root is None:
            from ..portable import default_portable_root
            portable_root = default_portable_root()
        self.portable_root = Path(portable_root)
        self.paths = None
        self.config = PortableConfig()
        self.database = None
        self.startup_error = None
        self.library_root = None

    # -- lifecycle ---------------------------------------------------------

    def on_mount(self) -> None:
        self._open()
        self.refresh_all()

    def _open(self) -> bool:
        """Open (or re-open) the portable root. Returns success."""
        self.startup_error = None
        try:
            paths = init_portable_root(self.portable_root)
            config = load_config(paths)
            database = Database(paths.root)
        except (PortableError, DatabaseError) as exc:
            self.startup_error = "%s：%s" % (
                getattr(exc, "code", type(exc).__name__),
                getattr(exc, "detail", str(exc)))
            return False

        self.paths = paths
        self.config = config
        self.database = database
        libraries = database.list_libraries()
        self.library_root = libraries[0]["root_path"] if libraries else None
        return True

    def on_unmount(self) -> None:
        if self.database is not None:
            self.database.close()
            self.database = None

    # -- compose -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        with TabbedContent(initial="pane-workbench"):
            with TabPane("1 工作台", id="pane-workbench"):
                with Vertical(classes="pane"):
                    yield Static("LiteratureManager v1.0.1 便携工作台", classes="pane-title")
                    yield DataTable(id="summary-table", zebra_stripes=True)
                    yield Static("", id="summary-note", classes="note")
                    yield Static("", id="onboarding", classes="onboarding")
                    yield Static(
                        "批量整理必须先计划、再审批、后执行（界面不跳过审批）：\n"
                        "1) litman plan --kind organize --output plan.json\n"
                        "2) litman approve --plan plan.json\n"
                        "3) litman apply --plan plan.json --approval <id>",
                        id="organize-guide", classes="note")
            with TabPane("2 浏览器", id="pane-browse"):
                yield Explorer(None, id="pane-explorer")
            with TabPane("3 获取", id="pane-acquire"):
                yield AcquisitionView(None, id="pane-acquisition")
            with TabPane("4 设置", id="pane-settings"):
                yield SettingsView(id="pane-settings-view")
            with TabPane("5 帮助", id="pane-help"):
                yield HelpView(id="pane-help-view")
        yield Footer()

    # -- refresh -----------------------------------------------------------

    def refresh_all(self) -> None:
        self.refresh_summary()
        self._refresh_explorer()
        self._refresh_acquisition()
        self._refresh_settings()

    def refresh_summary(self) -> None:
        table = self.query_one("#summary-table", DataTable)
        note = self.query_one("#summary-note", Static)
        onboarding = self.query_one("#onboarding", Static)
        if not table.columns:
            table.add_columns("项", "值")
        table.clear()

        if self.startup_error:
            table.add_row("启动状态", "失败")
            note.update(self.startup_error)
            onboarding.update("便携目录不可用。请按 4 进入「设置」，指定一个可写的目录。")
            return

        table.add_row("便携根", str(self.portable_root))
        table.add_row("数据库", "已打开" if self.database else "未打开")
        libraries = self.database.list_libraries() if self.database else []
        table.add_row("已登记库", str(len(libraries)))
        for row in libraries:
            table.add_row("· " + row["name"], row["root_path"])

        note.update("离线模式：不发起网络请求，不写入文献库。")
        onboarding.update("" if libraries else
                          "还没有学科库。按 4 进入「设置」添加第一个学科库，"
                          "或按 5 查看「帮助」快速上手。")

    def _refresh_explorer(self) -> None:
        try:
            explorer = self.query_one("#pane-explorer", Explorer)
        except Exception:  # noqa: BLE001 - not mounted yet
            return
        explorer.set_library(self.library_root)

    def _refresh_acquisition(self) -> None:
        try:
            view = self.query_one("#pane-acquisition", AcquisitionView)
        except Exception:  # noqa: BLE001
            return
        view.set_database(self.database)

    def _refresh_settings(self) -> None:
        try:
            view = self.query_one("#pane-settings-view", SettingsView)
        except Exception:  # noqa: BLE001
            return
        view.sync_from_app()

    # -- actions used by the settings tab ----------------------------------

    def switch_portable_root(self, new_root: str) -> tuple:
        if not new_root:
            return False, "请填写便携根目录路径"
        target = Path(new_root).expanduser()
        if self.database is not None:
            self.database.close()          # release .litman.lock before moving
            self.database = None
        previous = self.portable_root
        self.portable_root = target
        if not self._open():
            self.portable_root = previous
            self._open()                   # try to restore the old, working root
            return False, "切换失败：%s" % (self.startup_error or "未知原因")
        self.refresh_all()
        return True, "已切换到 %s（已初始化 7 个子目录并打开新数据库）" % self.portable_root

    def register_library(self, library_id: str, name: str, path: str) -> tuple:
        if self.database is None:
            return False, "数据库未打开"
        if not library_id or not name or not path:
            return False, "库 ID、名称、路径都必须填写"
        target = Path(path).expanduser()
        if not target.is_dir():
            return False, "路径不存在或不是文件夹：%s" % target
        try:
            self.database.register_library(library_id, name, str(target.resolve()))
        except DatabaseError as exc:
            return False, "%s：%s" % (exc.code, exc.detail)
        self.library_root = str(target.resolve())
        self.refresh_all()
        return True, "已登记学科库 %s → %s（未改动其中任何文件）" % (name, target)

    def save_settings(self, config: PortableConfig) -> tuple:
        if self.paths is None:
            return False, "便携目录尚未初始化"
        try:
            save_config(self.paths, config)
        except PortableError as exc:
            return False, "%s：%s" % (exc.code, exc.detail)
        self.config = config
        return True, "设置已保存到 %s" % self.paths.settings

    def action_tab(self, tab_id: str) -> None:
        self.query_one(TabbedContent).active = tab_id
