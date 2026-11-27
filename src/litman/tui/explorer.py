"""Read-only explorer widget: lists a library directory without touching it."""

from __future__ import annotations

from pathlib import Path

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import DataTable, Static

MAX_ROWS = 500


class Explorer(Vertical):
    """Directory listing for one library root. Never writes, deletes or moves."""

    def __init__(self, library_path: str | Path | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.library_path = Path(library_path) if library_path else None

    def compose(self) -> ComposeResult:
        yield Static("浏览器（只读）", classes="pane-title")
        yield DataTable(id="explorer-table", zebra_stripes=True)

    def on_mount(self) -> None:
        table = self.query_one("#explorer-table", DataTable)
        table.add_columns("相对路径", "字节", "后缀")
        self.refresh_listing()

    def on_show(self) -> None:
        self.refresh_listing()

    def set_library(self, library_path) -> None:
        """Rebind after mount, a root switch, or a new library registration."""
        self.library_path = Path(library_path) if library_path else None
        try:
            self.refresh_listing()
        except Exception:  # noqa: BLE001 - the table may not be mounted yet
            pass

    def refresh_listing(self) -> None:
        table = self.query_one("#explorer-table", DataTable)
        table.clear()
        if self.library_path is None or not self.library_path.is_dir():
            table.add_row("（未登记库路径）", "-", "-")
            return
        rows = 0
        for path in sorted(self.library_path.rglob("*")):
            if path.is_dir():
                continue
            rel = path.relative_to(self.library_path)
            try:
                size = path.stat().st_size
            except OSError:
                size = -1
            table.add_row(str(rel), str(size), path.suffix.lower())
            rows += 1
            if rows >= MAX_ROWS:
                table.add_row("… 已截断", "-", "-")
                break
