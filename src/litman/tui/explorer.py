"""页签 3：文献库（严格只读浏览）。

这一页是「看」的：列出某个学科库里有哪些文件、多大、什么后缀。它从不修改、
不移动、不删除库内任何文件，也不提供"整理/去重"的一键按钮——那类操作必须走
`litman plan → litman approve → litman apply` 三步，界面上只保留使用指引。
"""

from __future__ import annotations

from pathlib import Path

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Label, Select, Static

TAB_TITLE = "3 文献库（只读浏览，不改动任何文件）"
MAX_ROWS = 500

SAFETY_GUIDE = (
    "批量整理 / 去重 / 覆盖 / 删除 一律走安全三步（界面绝不绕过一次性审批）：\n"
    "1) litman plan    --portable-root <便携根> --library <库> --kind organize --output plan.json\n"
    "2) litman approve --portable-root <便携根> --plan plan.json\n"
    "3) litman apply   --portable-root <便携根> --plan plan.json --approval <上一步返回的 id>\n"
    "没有 --yes 这种开关，这是故意的：审批令牌一次性、绑定计划与库、30 分钟过期。"
)


class Explorer(Vertical):
    """Directory listing for one library root. Never writes, deletes or moves."""

    def __init__(self, library_path: str | Path | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.library_path = Path(library_path) if library_path else None
        self._syncing = False
        self._library_ids: list = []

    def compose(self) -> ComposeResult:
        yield Static(TAB_TITLE, classes="pane-title")
        yield Static("", id="library-summary", classes="note")
        with Horizontal(classes="row"):
            yield Label("切换学科库")
            yield Select([("（未登记学科库）", "")], id="library-select", allow_blank=False)
            yield Button("刷新列表", id="library-refresh")
        with VerticalScroll(id="library-body"):
            yield DataTable(id="explorer-table", zebra_stripes=True)
        yield Static(SAFETY_GUIDE, id="library-guide", classes="guide")

    def on_mount(self) -> None:
        table = self.query_one("#explorer-table", DataTable)
        table.add_columns("相对路径", "字节", "后缀")
        self.sync_from_app()

    def on_show(self) -> None:
        self.sync_from_app()

    # -- 状态同步 ---------------------------------------------------------

    def set_library(self, library_path) -> None:
        """Rebind after mount, a root switch, or a new library registration."""
        self.library_path = Path(library_path) if library_path else None
        self.refresh_listing()

    def sync_from_app(self) -> None:
        app = self.app
        libraries = app.libraries() if hasattr(app, "libraries") else []
        self._library_ids = [row["id"] for row in libraries]
        self._syncing = True
        try:
            select = self.query_one("#library-select", Select)
            if libraries:
                select.set_options([(row["name"] or row["id"], row["id"])
                                    for row in libraries])
                wanted = getattr(app, "target_library_id", None) or self._library_ids[0]
                if select.value != wanted and wanted in self._library_ids:
                    select.value = wanted
            else:
                select.set_options([("（未登记学科库）", "")])
                select.value = ""
            self.set_library(getattr(app, "library_root", None))
            self._paint_summary()
        finally:
            self._syncing = False

    def _paint_summary(self) -> None:
        app = self.app
        config = getattr(app, "config", None)
        mode = getattr(config, "workflow_mode", "two-stage")
        database = getattr(app, "database", None)
        root = self.library_path
        count = "-"
        if root is not None and Path(root).is_dir():
            try:
                count = str(sum(1 for _ in Path(root).rglob("*.pdf")))
            except OSError:
                count = "-"
        self.query_one("#library-summary", Static).update(
            "便携根 %s ｜ 数据库 %s ｜ 工作流 %s ｜ 当前库 %s ｜ PDF 约 %s 份"
            % (getattr(app, "portable_root", "-"),
               "已打开" if database is not None else "未打开",
               mode, root or "（未选择）", count))

    def refresh_listing(self) -> None:
        try:
            table = self.query_one("#explorer-table", DataTable)
        except Exception:  # noqa: BLE001 - 表格尚未挂载
            return
        table.clear()
        if self.library_path is None or not self.library_path.is_dir():
            table.add_row("（未登记库路径）", "-", "-")
            return
        rows = 0
        try:
            entries = sorted(self.library_path.rglob("*"))
        except OSError:
            table.add_row("（无法读取该路径）", "-", "-")
            return
        for path in entries:
            if path.is_dir():
                continue
            try:
                rel = path.relative_to(self.library_path)
            except ValueError:
                continue
            try:
                size = path.stat().st_size
            except OSError:
                size = -1
            table.add_row(str(rel), str(size), path.suffix.lower())
            rows += 1
            if rows >= MAX_ROWS:
                table.add_row("… 已截断", "-", "-")
                break

    # -- events -----------------------------------------------------------

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._syncing or event.select.id != "library-select":
            return
        value = event.value
        if isinstance(value, str) and value:
            self.app.set_target_library(value)
            self.set_library(getattr(self.app, "library_root", None))
            self._paint_summary()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "library-refresh":
            self.sync_from_app()
