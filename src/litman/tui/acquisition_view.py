"""Acquisition view: shows persisted job state. No network, no downloads."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import DataTable, Static

MAX_JOBS = 50


class AcquisitionView(Vertical):
    """Read-only projection of the ``jobs`` / ``job_items`` tables."""

    def __init__(self, database=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.database = database

    def compose(self) -> ComposeResult:
        yield Static("获取（离线视图，不发起网络请求）", classes="pane-title")
        yield DataTable(id="acquisition-table", zebra_stripes=True)

    def on_mount(self) -> None:
        self.query_one("#acquisition-table", DataTable).add_columns(
            "作业", "库", "阶段", "状态", "条目")
        self.refresh_jobs()

    def on_show(self) -> None:
        self.refresh_jobs()

    def set_database(self, database) -> None:
        """Rebind after mount or a portable-root switch, then repaint."""
        self.database = database
        try:
            self.refresh_jobs()
        except Exception:  # noqa: BLE001 - table may not be mounted yet
            pass

    def refresh_jobs(self) -> None:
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
