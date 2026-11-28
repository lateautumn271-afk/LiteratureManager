"""页签 1：引文与 DOI（DOFE 发现阶段，两段式的第一段）。

这一页只回答一个问题：**每一条引文对应哪个 DOI**。它绝不下载、绝不写目标库，
也绝不在用户没点按钮时联网——离线预览与联网检索是两个独立的显式动作。

GROBID 复选框默认勾选（v2.1）：本地没起 GROBID 时 `is_alive` 秒级返回 False，
PDF 字段自动退回内置解析器，不影响任何流程；`on_mount()` 依然零 socket 探测。

「一键无人值守运行」是**真端到端**：没做过检索就直接从输入跑
`run_pipeline(mode="unattended")`（发现 → 查 DOI → 多源下载/短路/校验/归档），
做过检索且输入没变则复用已确认条目、跳过重复查 DOI。

三级分级（A/B/C）说明「这条引文的题名有多可信」，与确认状态（confirmed /
review / not_found）正交：A 档才允许自动联网检索，B/C 档留在待核实里等人。
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from pathlib import Path

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Checkbox, DataTable, Input, Label, Static, TextArea

from ..discovery import DOFE_v6 as dofe
from ..discovery import BibRecord, Settings, save_bib_batch
from ..pipeline import DiscoveryResult, run_discovery
from ..runtime_log import write_runtime_log
from . import dofe_bridge

TAB_TITLE = "1 引文与 DOI（DOFE 发现阶段，不下载、不写库）"

STATUS_LABELS = {"confirmed": "已确认", "review": "待核实", "not_found": "未找到"}
MAX_TABLE_ROWS = 400

# 跑批期间必须置灰的按钮（防连点 + 跨页签互斥）
RUN_BUTTONS = ("#discover-offline", "#discover-search", "#discover-run-all",
               "#discover-push")


def status_label(record: BibRecord) -> str:
    return STATUS_LABELS.get(record.confirmation_status, record.confirmation_status)


class DiscoveryView(Vertical):
    """输入 PDF/引文 → 离线预览或联网检索 → 人工确认 → 推送到下载队列。"""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.result: DiscoveryResult | None = None
        self._records: list = []
        self.busy = False
        self._records_source: str | None = None    # 当前结果对应的输入文件
        self._running_buttons: list = []

    # -- compose -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Static(TAB_TITLE, classes="pane-title")
        yield Static(
            "输入 PDF/文本路径，或直接粘贴引文与 DOI 清单。离线预览零网络请求；"
            "联网检索只对本页输入生效，不会自动下载任何文件。",
            classes="note")
        with VerticalScroll(id="discover-scroll"):
            with Vertical(classes="card"):
                yield Label("① 输入来源")
                yield Input(id="discover-path-input",
                            placeholder="PDF 路径或 .txt 路径，例如 D:\\Downloads\\paper.pdf")
                yield TextArea(id="discover-text-area")
                with Horizontal(classes="row"):
                    yield Checkbox(
                        "启用本地 GROBID（离线预览与联网检索均生效，127.0.0.1:8070）",
                        id="discover-grobid", value=True)
                    yield Checkbox("启用 LLM 裁决", id="discover-llm")
            with Vertical(classes="card"):
                yield Label("② 操作")
                with Horizontal(classes="row", id="discover-actions"):
                    yield Button("离线解析/预览", id="discover-offline", variant="primary")
                    yield Button("联网检索 DOI", id="discover-search")
                    yield Button("一键无人值守运行", id="discover-run-all", variant="warning")
                yield Label("人工确认：先在下方表格选中一条「待核实」，再补填/确认 DOI")
                yield Input(id="discover-doi-input", placeholder="补填 DOI（可留空=用该条目已有 DOI）")
                with Horizontal(classes="row"):
                    yield Button("确认选中条目", id="discover-confirm")
                    yield Button("推送已确认条目到下载队列", id="discover-push",
                                 variant="success")
            with Vertical(classes="card"):
                yield Label("③ 结果")
                yield Static("", id="discover-summary")
                yield DataTable(id="discover-table", zebra_stripes=True, cursor_type="row")
        yield Static("", id="discover-status", classes="status-line")

    def on_mount(self) -> None:
        table = self.query_one("#discover-table", DataTable)
        table.add_columns("编号", "分级", "状态", "DOI", "作者", "年份", "标题", "来源")
        self._paint_summary()
        self.sync_from_app()
        # 挂载时若已有作业在跑（例如先点了页签 2），按钮要立刻是灰的
        self.apply_pipeline_busy(bool(getattr(self.app, "pipeline_busy", False)),
                                 getattr(self.app, "pipeline_busy_note", ""))

    def sync_from_app(self) -> None:
        """首次挂载与便携根切换后重画（本页不持有跨根状态）。"""
        self.apply_pipeline_busy(bool(getattr(self.app, "pipeline_busy", False)),
                                 getattr(self.app, "pipeline_busy_note", ""))

    # -- 按钮置灰 / 恢复 ---------------------------------------------------

    def apply_pipeline_busy(self, busy: bool, note: str = "") -> None:
        """被 app 的全局作业锁回调：跑批期间四个动作按钮一律置灰。"""
        self._set_buttons_enabled(not busy)

    def _set_buttons_enabled(self, enabled: bool) -> None:
        for selector in RUN_BUTTONS:
            try:
                self.query_one(selector, Button).disabled = not enabled
            except Exception:  # noqa: BLE001 - 尚未 compose
                continue

    # -- helpers -----------------------------------------------------------

    def set_status(self, message: str, ok: bool) -> None:
        widget = self.query_one("#discover-status", Static)
        widget.update(("✅ " if ok else "⚠️ ") + message)
        widget.set_class(ok, "status-ok")
        widget.set_class(not ok, "status-error")

    def _settings(self, *, use_llm: bool) -> Settings:
        """读取便携根里的 DOFE 配置（含数据源开关），只覆盖本次裁决开关。"""
        settings, _warning = dofe_bridge.load(self.app)
        settings.use_llm = bool(use_llm)
        settings.use_llm_confirm = bool(use_llm)
        return settings

    def resolve_input(self) -> Path:
        """把用户输入变成一份真实文件路径；粘贴文本写到便携根 temp/preview 下。"""
        raw = self.query_one("#discover-path-input", Input).value.strip().strip('"')
        if raw:
            path = Path(raw).expanduser()
            if not path.is_file():
                raise ValueError("文件不存在：%s" % path)
            return path

        text = self.query_one("#discover-text-area", TextArea).text
        if not text.strip():
            raise ValueError("请填写 PDF/文本路径，或在输入框里粘贴引文 / DOI 清单")
        payload = text if text.endswith("\n") else text + "\n"
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
        directory = Path(self.app.paths.temp) / "preview" if self.app.paths else None
        if directory is None:
            raise ValueError("便携目录尚未初始化，无法保存粘贴内容")
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / ("pasted-%s.txt" % digest)
        if not target.is_file():
            target.write_text(payload, encoding="utf-8", newline="\n")
        return target

    def _use_grobid(self) -> bool:
        return bool(self.query_one("#discover-grobid", Checkbox).value)

    def _use_llm(self) -> bool:
        return bool(self.query_one("#discover-llm", Checkbox).value)

    # -- 离线 / 联网 -------------------------------------------------------

    def run_offline(self) -> bool:
        """纯本地解析：不联网、不写目标库；GROBID 是否参与由复选框决定。"""
        if self.busy or getattr(self.app, "pipeline_busy", False):
            self.set_status("上一轮任务还在进行中，请稍候", False)
            return False
        try:
            path = self.resolve_input()
        except (ValueError, OSError) as exc:
            self.set_status(str(exc), False)
            return False
        use_grobid = self._use_grobid()
        try:
            result = run_discovery(path, paths=self.app.paths, config=self.app.config,
                                  use_grobid=use_grobid, use_llm=False, offline=True,
                                  settings=self._settings(use_llm=False))
        except Exception as exc:  # noqa: BLE001 - 任何解析失败都只报错，不崩界面
            self.set_status("离线解析失败：%s: %s" % (type(exc).__name__, exc), False)
            return False
        grobid_text = "已用本地 GROBID" if result.grobid_used else "未用 GROBID"
        self.apply_result(result, "离线解析完成（未发起任何外网请求，%s）" % grobid_text,
                          source_path=path)
        return True

    def start_search(self) -> bool:
        if self.busy or getattr(self.app, "pipeline_busy", False):
            self.set_status("上一轮任务还在进行中，请稍候", False)
            return False
        try:
            path = self.resolve_input()
        except (ValueError, OSError) as exc:
            self.set_status(str(exc), False)
            return False
        use_grobid = self._use_grobid()
        use_llm = self._use_llm()
        self.busy = True
        self.set_status("正在联网检索…（界面仍可切页签，完成后自动刷新表格）", True)
        self._search_worker(path, use_grobid, use_llm)
        return True

    @work(thread=True, exclusive=True, group="discover")
    def _search_worker(self, path: Path, use_grobid: bool, use_llm: bool) -> None:
        try:
            result = run_discovery(path, paths=self.app.paths, config=self.app.config,
                                   use_grobid=use_grobid, use_llm=use_llm, offline=False,
                                   settings=self._settings(use_llm=use_llm))
        except Exception as exc:  # noqa: BLE001
            detail = "联网检索失败：%s: %s" % (type(exc).__name__, exc)
            write_runtime_log(getattr(self.app, "paths", None), "ERROR",
                              "discovery_online_failed", detail)
            self.app.call_from_thread(self._finish_worker, None, detail, None)
            return
        self.app.call_from_thread(self._finish_worker, result, "联网检索完成", path)

    def _finish_worker(self, result, message: str, source_path=None) -> None:
        self.busy = False
        if result is None:
            self.set_status(message, False)
            return
        self.apply_result(result, message, source_path=source_path)

    # -- 结果渲染 ---------------------------------------------------------

    def apply_result(self, result: DiscoveryResult, message: str = "",
                     source_path=None) -> None:
        self.result = result
        self._records = list(result.records)
        self._records_source = str(source_path) if source_path is not None else None
        self._paint_table()
        self._paint_summary()
        self.app.record_discovery_result(result)
        if message:
            self.set_status("%s：A/B/C=%s，已确认 %d，待核实 %d，未找到 %d"
                            % (message, self._tier_text(result),
                               len(result.confirmed), len(result.review),
                               len(result.not_found)), True)

    def _tier_text(self, result: DiscoveryResult) -> str:
        counts = result.tier_counts or {}
        return "/".join(str(counts.get(name, 0)) for name in ("A", "B", "C"))

    def _paint_summary(self) -> None:
        widget = self.query_one("#discover-summary", Static)
        result = self.result
        if result is None:
            widget.update("还没有结果。先点「离线解析/预览」看清条目与分级，再决定要不要联网。")
            return
        grobid = "已用 GROBID" if result.grobid_used else "未用 GROBID"
        confirm = "已确认 %d" % len(result.confirmed)
        review = "待核实 %d" % len(result.review)
        missing = "未确认 %d" % len(result.not_found)
        line = ("输入类型 %s ｜ 分级 A/B/C=%s ｜ %s ｜ %s · %s · %s"
                % (result.input_kind, self._tier_text(result), grobid,
                   confirm, review, missing))
        if result.warnings:
            line += "\n提示：" + "；".join(result.warnings)
        if result.llm_summary.get("requested") and not result.llm_summary.get("applied"):
            line += "\nLLM 裁决未执行：%s" % result.llm_summary.get("reason", "")
        widget.update(line)

    def _paint_table(self) -> None:
        table = self.query_one("#discover-table", DataTable)
        table.clear()
        if not self._records:
            table.add_row("-", "-", "（暂无条目）", "-", "-", "-", "-", "-")
            return
        for index, record in enumerate(self._records[:MAX_TABLE_ROWS], start=1):
            table.add_row(
                str(index), record.tier or "-", status_label(record),
                record.doi or "（无）", record.first_author_family or "-",
                str(record.year or "-"), record.title or "（无题名）",
                record.source or record.decided_by or "-")
        if len(self._records) > MAX_TABLE_ROWS:
            table.add_row("…", "-", "已截断", "-", "-", "-",
                          "共 %d 条，仅显示前 %d 条" % (len(self._records), MAX_TABLE_ROWS), "-")

    # -- 人工确认 ---------------------------------------------------------

    def current_record(self) -> BibRecord | None:
        if not self._records:
            return None
        table = self.query_one("#discover-table", DataTable)
        index = table.cursor_row
        if index is None or not (0 <= index < len(self._records)):
            return None
        return self._records[index]

    def confirm_selected(self) -> tuple:
        """把选中的 review 条目升级为 confirmed（decided_by=human，tier=B）。"""
        if self.result is None:
            return False, "还没有结果可确认，请先解析或检索"
        record = self.current_record()
        if record is None:
            return False, "请先在表格里选中一条条目"
        if record.is_confirmed:
            return False, "这条已经是已确认状态"

        raw = self.query_one("#discover-doi-input", Input).value.strip()
        doi = record.doi
        if raw:
            candidate = dofe.tidy_doi(raw)
            if not dofe.is_doi(candidate):
                return False, "DOI 格式不正确：%s" % raw
            doi = candidate
        if not doi:
            return False, "这条没有可用 DOI：请在「补填 DOI」里填一个再确认"

        index = self._records.index(record)
        self._records[index] = replace(record, doi=doi, confirmation_status="confirmed",
                                       decided_by="human", tier="B")
        self._recount()
        self._paint_table()
        self._paint_summary()
        self.app.record_discovery_result(self.result)
        message = "已人工确认 %s（该条不再自动检索，直接进入下载队列）" % doi
        self.set_status(message, True)
        return True, message

    def _recount(self) -> None:
        self.result.records = list(self._records)
        self.result.confirmed = [r for r in self._records if r.is_confirmed]
        self.result.review = [r for r in self._records
                              if r.confirmation_status == "review"]
        self.result.not_found = [r for r in self._records
                                 if r.confirmation_status == "not_found"]

    def push_confirmed(self) -> tuple:
        confirmed = [r for r in self._records if r.is_confirmed and r.doi]
        if not confirmed:
            message = "没有已确认且带 DOI 的条目：先在表格里确认，或用 DOI 清单输入"
            self.set_status(message, False)
            return False, message
        added, skipped = self.app.push_confirmed_records(confirmed)
        message = ("已推送 %d 条到「2 下载与校验」队列（跳过 %d 条重复/无 DOI）。"
                   "本页不会自动下载任何文件。" % (added, skipped))
        self.set_status(message, True)
        return True, message

    # -- 一键无人值守 -----------------------------------------------------

    def run_unattended(self) -> tuple:
        """真·端到端：发现 → 查 DOI → 多源下载/短路/校验/归档，一次跑完。

        两种入口（都会走到同一个 `run_pipeline(mode="unattended")`）：

        * **刚做过检索/人工确认**（`self._records` 与当前输入一致）→ 复用已确认
          条目落盘批次，跳过重复查 DOI；
        * **直接填了路径就点**（`self._records` 为空）→ 从输入跑全链路，
          发现阶段的结果事后同步回本页表格。
        """
        mode = getattr(self.app.config, "workflow_mode", "two-stage")
        if mode != "unattended":
            message = ("当前是「两段式」模式：请先确认条目并点「推送已确认条目到下载队列」，"
                       "或到「5 设置」把工作流模式切到「一键无人值守」。")
            self.set_status(message, False)
            return False, message
        library_id = self.app.target_library_id
        if not library_id:
            message = "还没有可用的学科库：请先到「5 设置」登记一个，再回来运行"
            self.set_status(message, False)
            return False, message
        if self.busy or getattr(self.app, "pipeline_busy", False):
            message = (self.app.pipeline_busy_reason()
                       if getattr(self.app, "pipeline_busy", False)
                       else "上一轮任务还在进行中，请稍候")
            self.set_status(message, False)
            return False, message
        try:
            path = self.resolve_input()
        except (ValueError, OSError) as exc:
            self.set_status(str(exc), False)
            return False, str(exc)

        use_grobid = self._use_grobid()
        use_llm = self._use_llm()
        target = path
        reused = False
        confirmed = [r for r in self._records if r.is_confirmed and r.doi]
        if confirmed and self._records_match(path):
            directory = Path(self.app.paths.temp) / "preview"
            directory.mkdir(parents=True, exist_ok=True)
            target = save_bib_batch(confirmed, directory / "unattended-batch.json")
            reused = True

        self._begin_run("无人值守运行中…（破坏性替换仍会停在一次性审批）")
        note = "页签 1 一键无人值守" + ("（复用已确认条目）" if reused else "（端到端）")
        self.app.set_pipeline_busy(True, note)
        self._unattended_worker(target, library_id, use_grobid, use_llm, path, reused)
        return True, "已开始无人值守运行"

    def _records_match(self, path: Path) -> bool:
        """当前内存里的已确认条目是否就来自这份输入（避免拿旧结果跑新文件）。"""
        if not self._records_source:
            return False
        try:
            return Path(self._records_source).resolve() == Path(path).resolve()
        except OSError:
            return False

    def _begin_run(self, message: str) -> None:
        self.busy = True
        self._set_buttons_enabled(False)
        self.set_status(message, True)

    def _end_run(self) -> None:
        self.busy = False
        self._set_buttons_enabled(True)
        self.app.set_pipeline_busy(False)

    @work(thread=True, exclusive=True, group="pipeline")
    def _unattended_worker(self, target: Path, library_id: str, use_grobid: bool,
                           use_llm: bool, input_path: Path, reused: bool) -> None:
        from ..pipeline import run_pipeline

        try:
            result = run_pipeline(target, library_id=library_id, db=self.app.database,
                                  paths=self.app.paths, config=self.app.config,
                                  mode="unattended", use_grobid=use_grobid, use_llm=use_llm,
                                  on_progress=self._progress_relay)
        except Exception as exc:  # noqa: BLE001
            detail = "无人值守运行失败：%s: %s" % (type(exc).__name__, exc)
            write_runtime_log(getattr(self.app, "paths", None), "ERROR",
                              "unattended_failed", detail)
            self.app.call_from_thread(self._finish_unattended, None, detail, input_path,
                                      reused)
            return
        self.app.call_from_thread(self._finish_unattended, result, "", input_path, reused)

    def _progress_relay(self, event: dict) -> None:
        """工作线程里的进度回调 → 主线程更新状态栏（不做任何业务判断）。"""
        try:
            self.app.call_from_thread(self._on_progress, event)
        except Exception:  # noqa: BLE001 - 界面关闭中/未挂载时静默丢弃
            pass

    def _on_progress(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        stage = str(event.get("stage") or "")
        counts = event.get("counts") or {}
        index, total = event.get("index") or 0, event.get("total") or 0
        if stage in ("COMPLETED", "PAUSED"):
            label = "已暂停" if stage == "PAUSED" else "已完成"
            self.set_status(
                "无人值守%s [%d/%d]：新增 %d · 本库已有 %d · 失败 %d"
                % (label, index, total, counts.get("archived_new", 0),
                   counts.get("short_circuited_existing", 0), counts.get("failed", 0)), True)
            return
        doi = str(event.get("doi") or "") or "-"
        self.set_status(
            "无人值守运行中 [%d/%d]：%s（新增 %d · 本库已有 %d · 失败 %d）"
            % (index, total, doi, counts.get("archived_new", 0),
               counts.get("short_circuited_existing", 0), counts.get("failed", 0)), True)

    def _finish_unattended(self, result, error: str, input_path=None,
                           reused: bool = False) -> None:
        self._end_run()
        if result is None:
            self.set_status(error, False)
            return
        # 端到端跑完时把发现阶段的结果同步回本页表格（复用模式没有新发现）
        discovery = getattr(result, "discovery", None)
        if discovery is not None and not reused:
            self.apply_result(discovery, "无人值守已完成发现阶段",
                              source_path=input_path)
        self.app.record_pipeline_result(result)
        counts = result.counts or {}
        message = ("无人值守完成：新增归档 %d，本库已有 %d，跨库复制 %d，"
                   "离线挂起 %d，待审批 %d，待核实 %d，失败 %d"
                   % (counts.get("archived_new", 0), counts.get("short_circuited_existing", 0),
                      counts.get("short_circuited_copied", 0), counts.get("queued_offline", 0),
                      counts.get("need_approval", 0), counts.get("review", 0),
                      counts.get("failed", 0)))
        detail = getattr(result, "job_id", None)
        if detail:
            message += "（作业 #%s，失败明细见页签 4）" % detail
        self.set_status(message, True)
        if result.pending_approval_plans:
            self.app.action_tab("pane-review")

    # -- events -----------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "discover-offline":
            self.run_offline()
        elif button_id == "discover-search":
            self.start_search()
        elif button_id == "discover-confirm":
            self.confirm_selected()
        elif button_id == "discover-push":
            self.push_confirmed()
        elif button_id == "discover-run-all":
            self.run_unattended()
