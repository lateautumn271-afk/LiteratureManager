"""页签 4：待核实与报告。

把"没搞定的"集中到一页，让用户不必翻三个地方：

* DOFE 阶段没确认的条目（`review` / `not_found`）——缺 DOI、缺作者或 A 档以外；
* LM 执行阶段 `NEED_REVIEW` / `FAILED` / `NEED_APPROVAL` 的作业条目；
* 破坏性替换的一次性审批计划——**只显示** `plan_sha256` 与审批命令，界面里
  没有"直接覆盖"按钮，那正是 ADR-0003 要挡住的路径。

报告导出直接复用 `litman.reporting.exporter`：`success_dois.txt` 仍然只收
"state=SUCCESS 且库里确实存在归档文件"的条目，界面不另起一套口径。
"""

from __future__ import annotations

from pathlib import Path

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Label, Static

from ..archive import planner as planner_mod
from ..pipeline import explain_error_code
from ..reporting import export_doi_lists, export_job_report

TAB_TITLE = "4 待核实与报告（没搞定的都在这，覆盖/删除永远要人工审批）"
MAX_PLAN_FILES = 20

SOURCE_DISCOVERY = "DOFE 发现"
SOURCE_PIPELINE = "LM 执行"
SOURCE_APPROVAL = "破坏性审批"


def explain_with_code(code) -> str:
    """「中文原因（原始错误码）」——码保留，方便对照日志与开票。"""
    key = str(code or "").strip()
    if not key:
        return "未记录错误码（详情见 logs/litman.log）"
    reason = explain_error_code(key).rstrip("。")
    return "%s（%s）" % (reason, key)


class ReviewReportView(Vertical):
    """待核实条目汇总 + 一次性审批提示 + 报告导出。"""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._rows: list = []

    # -- compose -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(TAB_TITLE, classes="pane-title")
        yield Static("", id="review-summary", classes="note")
        with VerticalScroll(id="review-scroll"):
            yield DataTable(id="review-table", zebra_stripes=True, cursor_type="row")
            with Vertical(classes="card"):
                yield Label("待审批的破坏性计划（不会自动执行，也不会静默覆盖）")
                yield Static("", id="review-approvals")
            with Vertical(classes="card"):
                yield Label("导出报告（写入 <便携根>/reports/）")
                with Horizontal(classes="row"):
                    yield Button("导出最近作业 DOI 清单（TXT）", id="export-doi",
                                 variant="primary")
                    yield Button("导出完整报告（CSV + JSON）", id="export-report")
        yield Static("", id="review-status", classes="status-line")

    def on_mount(self) -> None:
        self.query_one("#review-table", DataTable).add_columns(
            "来源", "分类", "状态", "DOI", "标题", "说明")
        self.sync_from_app()

    def on_show(self) -> None:
        self.sync_from_app()

    # -- 状态同步 ---------------------------------------------------------

    def sync_from_app(self) -> None:
        self._paint_table()
        self._paint_summary()
        self._paint_approvals()

    def _paint_table(self) -> None:
        table = self.query_one("#review-table", DataTable)
        table.clear()
        rows = self.collect_rows()
        self._rows = rows
        if not rows:
            table.add_row("-", "-", "（暂无待核实条目）", "-", "-", "-")
            return
        for row in rows:
            table.add_row(row["source"], row["kind"], row["status"],
                          row["doi"] or "（无）", row["title"] or "（无题名）",
                          row["detail"])

    def collect_rows(self) -> list:
        """DOFE 未确认条目 + 最近作业的待核实/失败/待审批条目（按出现顺序）。"""
        rows = []
        titles = self._title_map()
        discovery = getattr(self.app, "last_discovery_result", None)
        if discovery is not None:
            for record in list(discovery.review) + list(discovery.not_found):
                rows.append({
                    "source": SOURCE_DISCOVERY,
                    "kind": "待核实" if record.confirmation_status == "review" else "未找到",
                    "status": record.confirmation_status,
                    "doi": record.doi, "title": record.title,
                    "author": record.first_author_family or "",
                    "detail": "缺 DOI 或题名不可信，先人工确认再进入下载链",
                })

        job_id = self.app.latest_job_id() if hasattr(self.app, "latest_job_id") else None
        plan_dois = {(plan.get("doi") or "").casefold() for plan in self._pending_plans()}
        if job_id is not None and getattr(self.app, "database", None) is not None:
            try:
                records = self.app.database._conn.execute(
                    "SELECT i.doi_key, i.stage, i.state, i.error_code, w.title AS work_title"
                    " FROM job_items i LEFT JOIN works w ON w.doi = lower(i.doi_key)"
                    " WHERE i.job_id = ?"
                    " AND (i.stage IN ('NEED_REVIEW','NEED_APPROVAL','FAILED')"
                    "      OR i.state = 'FAILED') ORDER BY i.id", (job_id,)).fetchall()
            except Exception:  # noqa: BLE001 - 只读查询失败不该炸界面
                records = []
            for row in records:
                doi = row["doi_key"]
                if row["stage"] == "NEED_APPROVAL" and (doi or "").casefold() in plan_dois:
                    continue      # 审批块里已经逐条列了，不重复占一行
                code = row["error_code"] or row["state"]
                rows.append({
                    "source": "%s #%s" % (SOURCE_PIPELINE, job_id),
                    "kind": "待审批" if row["stage"] == "NEED_APPROVAL" else "待核实",
                    "status": row["stage"], "doi": doi,
                    "title": row["work_title"] or titles.get((doi or "").casefold(), ""),
                    "author": "",
                    "detail": explain_with_code(code),
                })

        plans = getattr(getattr(self.app, "last_pipeline_result", None),
                        "pending_approval_plans", None) or []
        for plan in plans:
            rows.append({
                "source": SOURCE_APPROVAL,
                "kind": "待审批",
                "status": "NEED_APPROVAL",
                "doi": plan.get("doi"),
                "title": titles.get((plan.get("doi") or "").casefold(), ""),
                "author": "",
                "detail": "替换件已备好，等待一次性审批（plan_sha256=%s）"
                          % ((plan.get("plan_sha256") or "")[:16] or "（无）"),
            })
        return rows

    def _title_map(self) -> dict:
        """DOI → 标题：先取记忆里的结果，库里查不到时用它兜底补全「标题」列。"""
        titles: dict = {}
        discovery = getattr(self.app, "last_discovery_result", None)
        for record in getattr(discovery, "records", None) or []:
            if getattr(record, "doi", None) and getattr(record, "title", None):
                titles.setdefault(record.doi.casefold(), record.title)
        result = getattr(self.app, "last_pipeline_result", None)
        for item in getattr(result, "items", None) or []:
            doi = (item.get("doi") or "").casefold()
            if doi and item.get("title"):
                titles.setdefault(doi, item["title"])
        return titles

    def _paint_summary(self) -> None:
        widget = self.query_one("#review-summary", Static)
        rows = self._rows
        discovery = len([r for r in rows if r["source"] == SOURCE_DISCOVERY])
        pipeline = len([r for r in rows if r["source"] != SOURCE_DISCOVERY])
        plans = self._pending_plans()
        job_id = self.app.latest_job_id() if hasattr(self.app, "latest_job_id") else None
        widget.update(
            "待核实汇总：DOFE 阶段 %d 条 ｜ 执行阶段 %d 条 ｜ 待审批计划 %d 份 ｜ 最近作业 %s\n"
            "逐条失败原因见「说明」列；整批统计与按错误码拆解已写入 %s"
            % (discovery, pipeline, len(plans), "#%s" % job_id if job_id else "（无）",
               self._log_path()))

    def _pending_plans(self) -> list:
        result = getattr(self.app, "last_pipeline_result", None)
        return list(getattr(result, "pending_approval_plans", None) or [])

    def _log_path(self) -> str:
        paths = getattr(self.app, "paths", None)
        root = getattr(paths, "logs", None) or getattr(self.app, "portable_root", "")
        return str(Path(root) / "litman.log")

    def _paint_approvals(self) -> None:
        widget = self.query_one("#review-approvals", Static)
        plans = self._pending_plans()
        if not plans:
            widget.update("没有待审批的破坏性计划。\n"
                          "（目标库已有该 DOI 的登记文件但磁盘损坏时才会出现，"
                          "出现后必须人工审批，界面不会自动替换。）")
            return
        root = getattr(self.app, "portable_root", "")
        lines = []
        for plan in plans[:MAX_PLAN_FILES]:
            lines.append("· DOI %s（库 %s）"
                         % (plan.get("doi") or "-", plan.get("library_id") or "-"))
            lines.append("  旧文件：%s" % (plan.get("old_rel_path") or "-"))
            lines.append("  plan_sha256：%s" % (plan.get("plan_sha256") or "（计划未生成）"))
            plan_file = self._write_plan_file(plan)
            if plan_file is not None:
                lines.append("  审批：litman approve --portable-root \"%s\" --plan \"%s\""
                             % (root, plan_file))
                lines.append("  执行：litman apply   --portable-root \"%s\" --plan \"%s\" "
                             "--approval <上一步返回的 id>" % (root, plan_file))
            else:
                lines.append("  计划文件未生成（缺候选替换件），只能人工处理后重跑")
        if len(plans) > MAX_PLAN_FILES:
            lines.append("… 还有 %d 份未显示" % (len(plans) - MAX_PLAN_FILES))
        widget.update("\n".join(lines))

    def _write_plan_file(self, plan: dict) -> str | None:
        """把待审批计划落成 reports/ 下的 JSON，让 approve 有真文件可读。

        只新增 `reports/pending-plans/` 里的计划文件，绝不触碰任何学科库。
        """
        body = plan.get("plan")
        paths = getattr(self.app, "paths", None)
        if not body or paths is None:
            return None
        try:
            directory = Path(paths.reports) / "pending-plans"
            directory.mkdir(parents=True, exist_ok=True)
            digest = (plan.get("plan_sha256") or "")[:12] or "plan"
            return str(planner_mod.write_plan(body, directory / ("plan-%s.json" % digest)))
        except Exception:  # noqa: BLE001 - 落盘失败不影响展示其余信息
            return None

    def selected_row(self) -> dict | None:
        if not self._rows:
            return None
        table = self.query_one("#review-table", DataTable)
        index = table.cursor_row
        if index is None or not (0 <= index < len(self._rows)):
            return None
        return self._rows[index]

    def set_status(self, message: str, ok: bool) -> None:
        widget = self.query_one("#review-status", Static)
        widget.update(("✅ " if ok else "⚠️ ") + message)
        widget.set_class(ok, "status-ok")
        widget.set_class(not ok, "status-error")

    # -- 导出 -------------------------------------------------------------

    def export_doi_list(self) -> tuple:
        job_id = self.app.latest_job_id() if hasattr(self.app, "latest_job_id") else None
        if job_id is None or getattr(self.app, "database", None) is None:
            return self._fail("还没有可导出的作业")
        out_dir = Path(self.app.paths.reports) / ("job-%d-dois" % job_id)
        try:
            result = export_doi_lists(self.app.database, job_id, out_dir)
        except Exception as exc:  # noqa: BLE001
            return self._fail("导出失败：%s: %s" % (type(exc).__name__, exc))
        lists = result["lists"]
        message = ("已导出到 %s（success %d / review %d / failed %d 条；"
                   "success 只含真正归档为 SUCCESS 的条目）"
                   % (out_dir, lists["success_dois.txt"]["count"],
                      lists["review_dois.txt"]["count"], lists["failed_dois.txt"]["count"]))
        self.set_status(message, True)
        return True, message

    def export_full_report(self) -> tuple:
        job_id = self.app.latest_job_id() if hasattr(self.app, "latest_job_id") else None
        if job_id is None or getattr(self.app, "database", None) is None:
            return self._fail("还没有可导出的作业")
        reports = Path(self.app.paths.reports)
        csv_path = reports / ("job-%d.csv" % job_id)
        json_path = reports / ("job-%d.json" % job_id)
        try:
            csv_result = export_job_report(self.app.database, job_id, fmt="csv",
                                           output_path=csv_path)
            json_result = export_job_report(self.app.database, job_id, fmt="json",
                                            output_path=json_path)
        except Exception as exc:  # noqa: BLE001
            return self._fail("导出失败：%s: %s" % (type(exc).__name__, exc))
        message = ("已导出 %d 行到 %s 与 %s（其中成功 %d 行）"
                   % (csv_result["rows"], csv_path, json_path, csv_result["success_rows"]))
        self.set_status(message, True)
        return True, message

    def _fail(self, message: str) -> tuple:
        self.set_status(message, False)
        return False, message

    # -- events -----------------------------------------------------------

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        index = event.cursor_row
        if index is None or not (0 <= index < len(self._rows)):
            return
        row = self._rows[index]
        if hasattr(self.app, "select_review_entry"):
            self.app.select_review_entry(row["doi"], row["title"],
                                         row.get("author", ""))

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "export-doi":
            self.export_doi_list()
        elif event.button.id == "export-report":
            self.export_full_report()
