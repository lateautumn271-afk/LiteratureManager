"""页签 3：文献库（严格只读浏览）。

这一页是「看」的：列出某个学科库里有哪些文件、多大、什么后缀。它从不修改、
不移动、不删除库内任何文件，也不提供"整理/去重"的一键按钮——那类操作必须走
`litman plan → litman approve → litman apply` 三步，界面上只保留使用指引。

**性能纪律（v2.0.1）**：真实学科库动辄几万个文件，`sorted(rglob("*"))` 在 UI
主线程上跑一次就足以让人以为程序死了。所以：

* 切换学科库**不扫盘**，只把 `_dirty` 置真、把下拉框对齐；
* 只有用户真的站在页签 3（`on_show`）或点「刷新列表」时才扫；
* 扫描在后台线程用**单次 `os.walk`** 完成（顺带计数 PDF，不再跑第二遍）；
* 每次扫描带一个自增 `generation`，回写前比对——切库后旧的扫描结果绝不会
  覆盖新库的表格。
"""

from __future__ import annotations

import os
from pathlib import Path

from textual import work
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


def scan_tree(root, max_rows: int = MAX_ROWS) -> dict:
    """后台线程里跑的**单次**遍历：前 `max_rows` 条 + 全量 PDF 计数 + 总文件数。

    纯函数，不碰 Textual；任何 OSError 都降级成尽量多的结果而不是抛出去。
    """
    result = {"rows": [], "pdf_count": 0, "file_count": 0, "truncated": False,
              "error": None}
    if root is None:
        return result
    base = Path(root)
    if not base.is_dir():
        result["error"] = "路径不存在或不是文件夹：%s" % base
        return result
    try:
        for dirpath, dirnames, filenames in os.walk(str(base), onerror=None):
            dirnames.sort()
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                result["file_count"] += 1
                lowered = name.lower()
                if lowered.endswith(".pdf"):
                    result["pdf_count"] += 1
                if len(result["rows"]) < max_rows:
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        size = -1
                    rel = os.path.relpath(full, str(base))
                    result["rows"].append((rel.replace(os.sep, "/"), size,
                                           os.path.splitext(name)[1].lower()))
                else:
                    result["truncated"] = True
    except OSError as exc:
        result["error"] = str(exc)
    return result


class Explorer(Vertical):
    """Directory listing for one library root. Never writes, deletes or moves."""

    def __init__(self, library_path: str | Path | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.library_path = Path(library_path) if library_path else None
        self._syncing = False
        self._library_ids: list = []
        self._select_options: tuple = ()
        self._dirty = True
        self._generation = 0
        self._scan_cache: dict = {"pdf_count": None, "file_count": None,
                                  "truncated": False}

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
        self.request_listing()

    # -- 状态同步 ---------------------------------------------------------

    def set_library(self, library_path) -> None:
        """Rebind after mount, a root switch, or a new library registration.

        **只标脏不扫盘**：真实库可能有几万文件，切库时同步遍历会把界面冻住。
        真正的遍历交给 `request_listing()`（在屏上才起后台线程）。
        """
        new_path = Path(library_path) if library_path else None
        if new_path != self.library_path:
            self.library_path = new_path
            self._dirty = True
            self._scan_cache = {"pdf_count": None, "file_count": None,
                                "truncated": False}
        self._paint_summary()
        if self._dirty:
            self.request_listing()

    def sync_from_app(self) -> None:
        """对齐下拉框与摘要。**不扫盘**——扫盘交给 `request_listing()`。"""
        app = self.app
        libraries = app.libraries() if hasattr(app, "libraries") else []
        self._library_ids = [row["id"] for row in libraries]
        select = self.query_one("#library-select", Select)
        if libraries:
            options = tuple((row["name"] or row["id"], row["id"]) for row in libraries)
            wanted = getattr(app, "target_library_id", None) or self._library_ids[0]
        else:
            options = (("（未登记学科库）", ""),)
            wanted = ""
        self._syncing = True
        try:
            if options != self._select_options:
                self._select_options = options
                with select.prevent(Select.Changed):
                    select.set_options(options)
            if select.value != wanted:
                with select.prevent(Select.Changed):
                    select.value = wanted
            self.set_library(getattr(app, "library_root", None))
        finally:
            self._syncing = False

    def _paint_summary(self) -> None:
        app = self.app
        config = getattr(app, "config", None)
        mode = getattr(config, "workflow_mode", "two-stage")
        database = getattr(app, "database", None)
        root = self.library_path
        pdfs = self._scan_cache.get("pdf_count")
        files = self._scan_cache.get("file_count")
        if pdfs is None:
            counts = "尚未扫描"
        else:
            counts = "PDF %d 份 / 文件 %d 个%s" % (
                pdfs, files or 0,
                "（列表已截断）" if self._scan_cache.get("truncated") else "")
        self.query_one("#library-summary", Static).update(
            "便携根 %s ｜ 数据库 %s ｜ 工作流 %s ｜ 当前库 %s ｜ %s"
            % (getattr(app, "portable_root", "-"),
               "已打开" if database is not None else "未打开",
               mode, root or "（未选择）", counts))

    # -- 扫描 -------------------------------------------------------------

    def request_listing(self) -> None:
        """请求刷新列表：不在屏上就只标脏，等用户真的切过来再扫。"""
        self._dirty = True
        try:
            visible = self.is_on_screen
        except Exception:  # noqa: BLE001 - 尚未挂载
            visible = False
        if visible:
            self._scan_async()

    def refresh_listing(self) -> None:
        """同步刷新（既有单测直接调用它，必须仍然安全工作）。

        界面路径走 `request_listing()` → 后台线程；这里保留给小数据量/测试使用。
        """
        try:
            table = self.query_one("#explorer-table", DataTable)
        except Exception:  # noqa: BLE001 - 表格尚未挂载
            return
        self._generation += 1
        data = scan_tree(self.library_path)
        self._apply_scan(data, self._generation, table)

    def _apply_scan(self, data: dict, generation: int, table: DataTable) -> None:
        if generation != self._generation:
            return                       # 切过库了，旧结果丢弃
        self._scan_cache = {"pdf_count": data["pdf_count"],
                            "file_count": data["file_count"],
                            "truncated": data["truncated"]}
        self._dirty = False
        table.clear()
        if data.get("error"):
            table.add_row("（%s）" % data["error"], "-", "-")
        elif not data["rows"]:
            table.add_row("（该库暂无文件）", "-", "-")
        else:
            for rel, size, suffix in data["rows"]:
                table.add_row(rel, str(size), suffix)
            if data["truncated"]:
                table.add_row("… 已截断", "-",
                              "共 %d 个文件，仅显示前 %d 条"
                              % (data["file_count"], MAX_ROWS))
        self._paint_summary()

    @work(thread=True, exclusive=True, group="explorer")
    def _scan_async(self) -> None:
        """后台单次 `os.walk`。用 generation 而不是布尔锁做并发保护：
        `exclusive=True` 会取消排队中的旧请求，而 generation 保证「切库后旧结果
        绝不覆盖新库」。
        """
        generation = self._generation + 1
        self._generation = generation
        data = scan_tree(self.library_path)
        try:
            table = self.query_one("#explorer-table", DataTable)
        except Exception:  # noqa: BLE001 - 页签被卸载
            return
        self.app.call_from_thread(self._apply_scan, data, generation, table)

    # -- events -----------------------------------------------------------

    def on_select_changed(self, event: Select.Changed) -> None:
        if self._syncing or event.select.id != "library-select":
            return
        value = event.value
        if not isinstance(value, str) or not value:
            return
        # 短路：值与 app 现状一致时不做事（否则 app ⇄ Explorer 互相触发）。
        if value == getattr(self.app, "target_library_id", None):
            return
        self.app.set_target_library(value)     # 只更新路径 + 标脏，不扫盘

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "library-refresh":
            self.sync_from_app()
            self.request_listing()
