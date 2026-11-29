"""页签 5：设置（便携根、学科库、预算、工作流模式、代理、DOFE 数据源、外挂状态、
下载来源模块）。

V2.3 起这一页还负责"阶段二下载源"的拆装：内置源可停用/恢复，自定义 `.py` 模块
可校验、导入（**默认停用**）、启用、移除。界面只调用
:mod:`litman.acquisition.source_registry`，不自己拼装下载链。

三条硬规则写在这一页的实现里，而不是文档里：

1. **不存密钥**。配置文件里任何 `api_key / token / secret / password` 字段都会被
   `portable.find_sensitive` 拒写；界面上只显示「已配置 / 未配置」。
2. **不自动联网**。启动阶段一次网络探测都不做；`#check-network` 只有用户点下去
   才运行，而且只在后台线程里做（代理语法 + 本地回环 GROBID）。
3. **代理不带动系统**。填的地址只影响本进程的 opener，不改系统代理、不关 TLS
   校验；带用户名密码的 URL 直接拒绝（凭证只从环境变量读）。
"""

from __future__ import annotations

import os

from textual import work
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Checkbox, DataTable, Input, Label, Select, Static

from ..acquisition import source_registry
from ..discovery import collect_status
from ..portable import PortableConfig, PortableError, normalize_proxy_url
from . import dofe_bridge

ENV_KEYS = ("OPENALEX_API_KEY", "CORE_API_KEY", "BHL_API_KEY", "UNPAYWALL_EMAIL")
DOFE_ENV_KEYS = ("DOFE_LLM_CMD", "DOFE_S2_KEY", "DOFE_LLM_TIMEOUT")
MB = 1024 * 1024
WORKFLOW_OPTIONS = (("两段式（先确认 DOI，再执行）", "two-stage"),
                    ("一键无人值守（仍守破坏性审批红线）", "unattended"))


class SettingsView(VerticalScroll):
    """All the knobs a first-time user needs, with no secrets on screen."""

    def compose(self) -> ComposeResult:
        yield Static("5 设置（所有数据都在便携根里，不写系统 AppData）", classes="pane-title")

        with Vertical(classes="card"):
            yield Label("便携根目录（数据都放在这里，不写 AppData）")
            yield Input(id="root-input", placeholder="D:\\LM-Portable")
            with Horizontal(classes="row"):
                yield Button("切换并初始化便携根目录", id="switch-root", variant="primary")

        with Vertical(classes="card"):
            yield Label("登记学科库（只登记路径，不改动其中的任何文件）")
            yield Input(id="lib-id-input", placeholder="库 ID，例如 main")
            yield Input(id="lib-name-input", placeholder="显示名称，例如 主库")
            yield Input(id="lib-path-input", placeholder="本地文件夹，例如 D:\\Books")
            with Horizontal(classes="row"):
                yield Button("登记学科库", id="add-library")

        with Vertical(classes="card"):
            yield Label("工作流模式")
            yield Select(list(WORKFLOW_OPTIONS), id="workflow-mode-select",
                         allow_blank=False)
            yield Label("共享网络代理地址（留空 = 跟随系统代理 / Mihomo TUN）")
            yield Input(id="proxy-url-input", placeholder="http://127.0.0.1:7890")
            with Horizontal(classes="row"):
                yield Button("只读连通性检测（代理语法 + 本地 GROBID）", id="check-network")
            yield Static("", id="network-status")
            # 数据库即使被锁，这一页依然要能如实说明状态并保留已保存的配置。
            yield Static("", id="settings-db-status")

        with Vertical(classes="card"):
            yield Label("常用配置")
            yield Label("temp 总配额（MB）")
            yield Input(id="temp-max-input", placeholder="100")
            yield Label("temp 最长保留（天）")
            yield Input(id="temp-age-input", placeholder="7")
            yield Label("单文件上限（MB，留空=不限制）")
            yield Input(id="single-max-input", placeholder="留空")
            yield Label("文献库旧 .part 清理阈值（小时）")
            yield Input(id="legacy-hours-input", placeholder="24")
            yield Label("来源顺序（逗号分隔）")
            yield Input(id="source-order-input", placeholder="scihub,openalex")
            yield Label("查源并发度（1–8，默认 4）")
            yield Input(id="prefetch-concurrency-input", placeholder="4")
            with Horizontal(classes="row"):
                yield Button("保存设置", id="save-settings", variant="success")

        with Vertical(classes="card"):
            yield Label("DOFE 数据源开关（写入 config/dofe_settings.json，不含任何密钥）")
            yield Static(
                "下载链同时询问的合法 OA 源（v2.3.1 已模块化，可在下方逐项拆装）：\n"
                "OpenAlex 官方全文托管（需 OPENALEX_API_KEY）、Europe PMC、OpenAIRE（免 Key）、\n"
                "OpenAlex、Semantic Scholar、Unpaywall（需 UNPAYWALL_EMAIL）、\n"
                "CORE（需 CORE_API_KEY）、BHL（需 BHL_API_KEY）、Internet Archive。\n"
                "缺 Key 的来源自动跳过并记 SKIPPED_NO_KEY，不影响其它来源；\n"
                "scihub 始终为政策占位、默认禁用。",
                classes="note", id="oa-source-note")
            with Horizontal(classes="row"):
                yield Checkbox("Europe PMC", id="dofe-europepmc", value=True)
                yield Checkbox("OpenAlex", id="dofe-openalex", value=True)
                yield Checkbox("Semantic Scholar", id="dofe-semantic-scholar", value=True)
                yield Checkbox("LLM 裁决", id="dofe-llm", value=False)
            with Horizontal(classes="row"):
                yield Button("保存 DOFE 数据源开关", id="save-dofe-sources")
            yield Static("", id="dofe-status")

        with Vertical(classes="card"):
            yield Label("下载来源模块（可拆卸内置源 + 自定义插件）")
            yield Static(
                "内置源可随时停用/恢复；scihub 是永久禁用的策略占位。\n"
                "自定义模块存放在 <便携根>/config/source_plugins/，导入后**默认停用**，"
                "需显式启用才会参与下载链；未启用的模块连顶层代码都不会执行。\n"
                "只导入你信任的模块；所有候选链接仍会强制脱敏并经过双重校验与审批闸门。",
                classes="note", id="source-modules-note")
            yield DataTable(id="source-modules-table", zebra_stripes=True,
                            cursor_type="row")
            with Horizontal(classes="row"):
                yield Button("启用选中来源", id="source-enable")
                yield Button("停用选中来源", id="source-disable")
                yield Button("移除自定义来源", id="source-remove")
                yield Button("刷新来源列表", id="source-refresh")
            yield Input(id="plugin-file-input",
                        placeholder="自定义来源 .py 路径，例如 D:\\my_repo_source.py")
            with Horizontal(classes="row"):
                yield Button("校验模块（只读）", id="plugin-validate")
                yield Button("导入自定义模块（默认停用）", id="plugin-import",
                             variant="primary")
            yield Static("", id="source-modules-status")

        with Vertical(classes="card"):
            yield Label("外挂与凭证状态（只读，不显示任何明文）")
            yield Static("", id="env-status")
            yield Static("", id="ext-status")

        yield Static("", id="settings-status", classes="status-line")

    # -- lifecycle ---------------------------------------------------------

    def on_mount(self) -> None:
        self.query_one("#source-modules-table", DataTable).add_columns(
            "来源 ID", "名称", "类型", "配置", "实际生效", "说明")
        self.sync_from_app()

    def sync_from_app(self) -> None:
        app = self.app
        config = getattr(app, "config", None)
        root = getattr(app, "portable_root", None)
        self.query_one("#root-input", Input).value = str(root) if root else ""

        if config is not None:
            self.query_one("#temp-max-input", Input).value = str(
                max(1, config.temp_max_bytes // MB))
            self.query_one("#temp-age-input", Input).value = str(config.temp_max_age_days)
            single = config.temp_single_file_max_bytes
            self.query_one("#single-max-input", Input).value = (
                "" if single is None else str(max(1, single // MB)))
            self.query_one("#legacy-hours-input", Input).value = str(
                config.legacy_part_max_age_hours)
            self.query_one("#source-order-input", Input).value = ",".join(config.source_order)
            self.query_one("#prefetch-concurrency-input", Input).value = str(
                getattr(config, "prefetch_concurrency", 4))
            self.query_one("#proxy-url-input", Input).value = config.proxy_url or ""
            select = self.query_one("#workflow-mode-select", Select)
            mode = getattr(config, "workflow_mode", "two-stage")
            if select.value != mode:
                # 程序侧赋值必须屏蔽 Changed：Textual 的消息是异步投递的，
                # 用布尔量挡不住（v2.0.0 死循环根因）。
                with select.prevent(Select.Changed):
                    select.value = mode

        self._paint_db_status()
        self._paint_env()
        self._sync_dofe_sources()
        self._paint_sources()

    def _paint_db_status(self) -> None:
        app = self.app
        database = getattr(app, "database", None)
        error = getattr(app, "startup_error", None)
        widget = self.query_one("#settings-db-status", Static)
        if database is not None:
            widget.update("数据库：已打开 %s" % getattr(app, "portable_root", ""))
        elif error:
            widget.update("数据库：未打开 —— %s\n（配置仍按磁盘上已保存的值显示；"
                          "修复后到顶部横幅点「重试打开数据库」）" % error)
        else:
            widget.update("数据库：未打开（原因未知，见 logs/litman.log）")

    def _paint_env(self) -> None:
        present = [name for name in ENV_KEYS if os.environ.get(name)]
        missing = [name for name in ENV_KEYS if not os.environ.get(name)]
        self.query_one("#env-status", Static).update(
            "已通过环境变量配置：%s\n未配置：%s\n（值不会显示，也不会写入配置文件）"
            % (", ".join(present) or "无", ", ".join(missing) or "无"))
        dofe_present = [name for name in DOFE_ENV_KEYS if os.environ.get(name)]
        dofe_missing = [name for name in DOFE_ENV_KEYS if not os.environ.get(name)]
        self.query_one("#ext-status", Static).update(
            "DOFE 外挂：已配置 %s ｜ 未配置 %s\n"
            "GROBID 位于 127.0.0.1:8070（可选；缺失时 PDF 字段退回内置解析器，"
            "按「只读连通性检测」才会去探测）"
            % (", ".join(dofe_present) or "无", ", ".join(dofe_missing) or "无"))

    def _sync_dofe_sources(self) -> None:
        settings, warning = dofe_bridge.load(self.app)
        self.query_one("#dofe-europepmc", Checkbox).value = bool(settings.use_europepmc)
        self.query_one("#dofe-openalex", Checkbox).value = bool(settings.use_openalex)
        self.query_one("#dofe-semantic-scholar", Checkbox).value = bool(
            settings.use_semantic_scholar)
        self.query_one("#dofe-llm", Checkbox).value = bool(settings.use_llm)
        self.query_one("#dofe-status", Static).update(
            warning or "当前：Europe PMC=%s ｜ OpenAlex=%s ｜ Semantic Scholar=%s ｜ LLM=%s"
            % tuple("开" if flag else "关" for flag in (
                settings.use_europepmc, settings.use_openalex,
                settings.use_semantic_scholar, settings.use_llm)))

    def set_status(self, message: str, ok: bool) -> None:
        widget = self.query_one("#settings-status", Static)
        widget.update(("✅ " if ok else "⚠️ ") + message)
        widget.set_class(ok, "status-ok")
        widget.set_class(not ok, "status-error")

    # -- 下载来源模块 -----------------------------------------------------

    def _source_rows(self) -> list:
        return getattr(self, "_source_entries", [])

    def _paint_sources(self) -> None:
        """只读刷新：list_sources 对未启用插件只做 AST，不执行任何代码。

        刷新会重建表格，光标默认回到第一行；这里记住并恢复原选中项——否则用户
        点完「启用」再点「停用」，第二次会打到最上面那行（scihub）。
        """
        table = self.query_one("#source-modules-table", DataTable)
        previous = None
        selected = self.selected_source()
        if selected is not None:
            previous = selected["name"]
        table.clear()
        self._source_entries = []
        paths = getattr(self.app, "paths", None)
        config = getattr(self.app, "config", None)
        if paths is None or config is None:
            table.add_row("-", "便携目录未初始化", "-", "-", "-",
                          "先完成启动或切换便携根")
            return
        try:
            entries = source_registry.list_sources(paths, config)
        except Exception as exc:  # noqa: BLE001 - 只读失败不该炸设置页
            table.add_row("-", "读取失败", "-", "-", "-", type(exc).__name__)
            return
        self._source_entries = entries
        for row in entries:
            if row["policy_locked"]:
                configured = "策略锁定"
            else:
                configured = "启用" if row["enabled"] else "停用"
            note = row["description"]
            if row["missing_env"]:
                note += " ｜ 缺环境变量: %s" % ",".join(row["missing_env"])
            if row["load_error"]:
                note += " ｜ 加载错误: %s" % row["load_error"]
            elif row.get("needs_validation"):
                note += " ｜ 需「校验模块」后才能读取清单"
            if row["kind"] == "custom":
                note += " ｜ 文件: %s" % row["file_path"]
            table.add_row(row["name"], row["display_name"], row["kind"], configured,
                          "是" if row["effective_enabled"] else "否", note)
        if previous:
            for index, row in enumerate(entries):
                if row["name"] == previous:
                    table.move_cursor(row=index)
                    break

    def selected_source(self) -> dict | None:
        rows = self._source_rows()
        if not rows:
            return None
        table = self.query_one("#source-modules-table", DataTable)
        index = table.cursor_row
        if index is None or not (0 <= index < len(rows)):
            return None
        return rows[index]

    def _source_status(self, message: str, ok: bool) -> None:
        widget = self.query_one("#source-modules-status", Static)
        widget.update(("✅ " if ok else "⚠️ ") + message)
        widget.set_class(ok, "status-ok")
        widget.set_class(not ok, "status-error")

    def _adopt_source_config(self, new_config: PortableConfig, result: dict) -> tuple:
        """把注册中心返回的新配置接回 app；失败时保持原样。"""
        if not result.get("ok"):
            code = result.get("error", "E_SOURCE")
            detail = result.get("detail") or ""
            message = "%s：%s" % (code, detail) if detail else code
            self._source_status(message, False)
            return False, message
        if new_config is not None:
            self.app.config = new_config
        self.app.refresh_all()
        return True, ""

    def toggle_source(self, enable: bool) -> tuple:
        row = self.selected_source()
        if row is None:
            message = "请先在来源表里选中一行"
            self._source_status(message, False)
            return False, message
        paths = getattr(self.app, "paths", None)
        if paths is None:
            message = "便携目录未初始化，无法管理来源"
            self._source_status(message, False)
            return False, message
        new_config, result = source_registry.set_source_enabled(
            paths, self.app.config, row["name"], enable)
        if result.get("ok"):
            state = "启用" if enable else "停用"
            message = "已%s来源 %s（实际生效：%s）" % (
                state, result.get("name"),
                "是" if result.get("effective_enabled") else "否")
            if enable and not result.get("effective_enabled"):
                message += "；缺少必需环境变量时该源会自动跳过"
        else:
            message = ""
        ok, error = self._adopt_source_config(new_config, result)
        self._source_status(message or error, ok)
        return ok, message or error

    def remove_source(self) -> tuple:
        row = self.selected_source()
        if row is None:
            message = "请先在来源表里选中一行"
            self._source_status(message, False)
            return False, message
        paths = getattr(self.app, "paths", None)
        if paths is None:
            message = "便携目录未初始化，无法管理来源"
            self._source_status(message, False)
            return False, message
        new_config, result = source_registry.remove_custom_source(
            paths, self.app.config, row["name"])
        message = ("已删除自定义来源 %s（文件与配置引用均已清理）" % result.get("name")
                   if result.get("ok") else "")
        ok, error = self._adopt_source_config(new_config, result)
        self._source_status(message or error, ok)
        return ok, message or error

    def _plugin_path(self) -> str:
        return self.query_one("#plugin-file-input", Input).value.strip().strip('"')

    def validate_plugin(self) -> tuple:
        raw = self._plugin_path()
        if not raw:
            message = "请填写自定义来源 .py 路径"
            self._source_status(message, False)
            return False, message
        report = source_registry.validate_plugin_file(raw)
        if report["ok"]:
            manifest = report["manifest"] or {}
            message = ("校验通过：%s（%s v%s）。导入后默认停用，需显式启用。"
                       % (manifest.get("name"), manifest.get("display_name"),
                          manifest.get("version")))
            if report["warnings"]:
                message += " 提示：" + "；".join(report["warnings"])
        else:
            message = "校验失败：" + "、".join(report["errors"])
        self._source_status(message, bool(report["ok"]))
        return bool(report["ok"]), message

    def import_plugin(self) -> tuple:
        raw = self._plugin_path()
        if not raw:
            message = "请填写自定义来源 .py 路径"
            self._source_status(message, False)
            return False, message
        paths = getattr(self.app, "paths", None)
        if paths is None:
            message = "便携目录未初始化，无法导入"
            self._source_status(message, False)
            return False, message
        result = source_registry.import_plugin_file(paths, raw)
        if result.get("ok"):
            message = ("已导入 %s 到 <便携根>/config/source_plugins/（默认停用；"
                       "在表格里选中它再点「启用选中来源」）" % result["name"])
            self._paint_sources()
        elif result.get("error") == "E_PLUGIN_EXISTS":
            message = "同名模块已存在：先「移除自定义来源」再导入，或直接覆盖替换"
        else:
            message = "导入失败：%s" % (result.get("error") or "未知原因")
        self._source_status(message, bool(result.get("ok")))
        return bool(result.get("ok")), message

    # -- 保存普通设置 -----------------------------------------------------

    def apply_settings(self) -> tuple:
        def number(widget_id, cast=int):
            raw = self.query_one(widget_id, Input).value.strip()
            if not raw:
                raise ValueError("请填写 %s" % widget_id)
            return cast(raw)

        single_raw = self.query_one("#single-max-input", Input).value.strip()
        workflow = self.query_one("#workflow-mode-select", Select).value
        proxy_raw = self.query_one("#proxy-url-input", Input).value.strip()
        try:
            config = PortableConfig(
                temp_max_bytes=max(1, number("#temp-max-input")) * MB,
                temp_max_age_days=max(1, number("#temp-age-input")),
                temp_single_file_max_bytes=(None if not single_raw
                                            else max(1, number("#single-max-input")) * MB),
                legacy_part_max_age_hours=max(1, number("#legacy-hours-input")),
                source_order=[part.strip() for part in
                              self.query_one("#source-order-input", Input).value.split(",")
                              if part.strip()] or ["openalex"],
                libraries=dict(getattr(self.app.config, "libraries", {}) or {}),
                workflow_mode=workflow if isinstance(workflow, str) and workflow else "two-stage",
                proxy_url=proxy_raw or None,
                # 保存代理/配额时绝不能把用户已经调好的来源开关重置掉。
                disabled_sources=list(getattr(self.app.config, "disabled_sources", []) or []),
                enabled_custom_sources=list(
                    getattr(self.app.config, "enabled_custom_sources", []) or []),
                # V2.4：查源并发度（只影响"查源"，下载与归档仍是单线程）。
                prefetch_concurrency=int(
                    self.query_one("#prefetch-concurrency-input", Input).value.strip()
                    or 4),
            )
        except (ValueError, PortableError) as exc:
            message = "配置无效：%s" % exc
            self.set_status(message, False)
            return False, message

        ok, message = self.app.save_settings(config)
        self.set_status(message, ok)
        if ok:
            self.sync_from_app()
        return ok, message

    # -- 保存 DOFE 数据源 -------------------------------------------------

    def save_dofe_sources(self) -> tuple:
        settings, _warning = dofe_bridge.load(self.app)
        settings.use_europepmc = bool(self.query_one("#dofe-europepmc", Checkbox).value)
        settings.use_openalex = bool(self.query_one("#dofe-openalex", Checkbox).value)
        settings.use_semantic_scholar = bool(
            self.query_one("#dofe-semantic-scholar", Checkbox).value)
        settings.use_llm = bool(self.query_one("#dofe-llm", Checkbox).value)
        settings.use_llm_confirm = settings.use_llm
        ok, message = dofe_bridge.save(self.app, settings)
        if ok:
            self.query_one("#dofe-status", Static).update(message)
        self.set_status(message, ok)
        return ok, message

    # -- 只读连通性检测（仅用户点击触发） ---------------------------------

    def check_network(self) -> bool:
        raw = self.query_one("#proxy-url-input", Input).value.strip()
        self.query_one("#network-status", Static).update("正在检测…（后台线程，不阻塞界面）")
        self._network_worker(raw)
        return True

    @work(thread=True, exclusive=True, group="netcheck")
    def _network_worker(self, proxy_raw: str) -> None:
        try:
            proxy_note = self._proxy_note(proxy_raw)
            status = collect_status()
        except Exception as exc:  # noqa: BLE001 - 检测失败只报错
            self.app.call_from_thread(self._finish_network,
                                      "检测失败：%s: %s" % (type(exc).__name__, exc), False)
            return
        grobid = status.get("grobid", {})
        env = status.get("dofe_env", {})
        lines = [proxy_note,
                 "GROBID：%s（%s）" % ("可用" if grobid.get("available") else "未检测到",
                                     grobid.get("detail", "")),
                 "LLM 命令：%s" % ("已配置 %s" % env.get("llm_cmd_program")
                                  if env.get("llm_cmd_configured") else "未配置（裁决链路静默跳过）"),
                 "Semantic Scholar 密钥：%s" % ("已配置" if env.get("s2_key_configured")
                                               else "未配置"),
                 "其它合法 OA 源：CORE / BHL 需 CORE_API_KEY / BHL_API_KEY；"
                 "Unpaywall 需 UNPAYWALL_EMAIL；OpenAIRE 免 Key"]
        self.app.call_from_thread(self._finish_network, "\n".join(lines), True)

    def _proxy_note(self, raw: str) -> str:
        if not raw:
            return "代理：未填写 → 跟随系统代理 / Mihomo TUN（不改动系统设置）"
        try:
            value = normalize_proxy_url(raw)
        except PortableError as exc:
            return "代理：语法不合法 —— %s：%s" % (exc.code, exc.detail)
        return "代理：语法合法 %s（仅影响本进程，不带凭证）" % value

    def _finish_network(self, message: str, ok: bool) -> None:
        self.query_one("#network-status", Static).update(message)
        self.set_status("连通性检测完成（只读，未改动任何配置）" if ok else message, ok)

    # -- events -----------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        if button_id == "switch-root":
            new_root = self.query_one("#root-input", Input).value.strip()
            ok, message = self.app.switch_portable_root(new_root)
            self.set_status(message, ok)
            if ok:
                self.sync_from_app()
        elif button_id == "add-library":
            ok, message = self.app.register_library(
                self.query_one("#lib-id-input", Input).value.strip(),
                self.query_one("#lib-name-input", Input).value.strip(),
                self.query_one("#lib-path-input", Input).value.strip())
            self.set_status(message, ok)
        elif button_id == "save-settings":
            self.apply_settings()
        elif button_id == "save-dofe-sources":
            self.save_dofe_sources()
        elif button_id == "check-network":
            self.check_network()
        elif button_id == "source-enable":
            self.toggle_source(True)
        elif button_id == "source-disable":
            self.toggle_source(False)
        elif button_id == "source-remove":
            self.remove_source()
        elif button_id == "source-refresh":
            self._paint_sources()
            self._source_status("来源列表已刷新（只读，未改动任何配置）", True)
        elif button_id == "plugin-validate":
            self.validate_plugin()
        elif button_id == "plugin-import":
            self.import_plugin()
