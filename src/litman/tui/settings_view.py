"""Settings tab: portable root, library registration, budgets, credential status."""

from __future__ import annotations

import os

from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, Label, Static

ENV_KEYS = ("OPENALEX_API_KEY", "CORE_API_KEY", "BHL_API_KEY", "UNPAYWALL_EMAIL")
MB = 1024 * 1024


class SettingsView(VerticalScroll):
    """All the knobs a first-time user needs, with no secrets on screen."""

    def compose(self) -> ComposeResult:
        yield Static("设置", classes="pane-title")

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
            with Horizontal(classes="row"):
                yield Button("保存设置", id="save-settings", variant="success")

        with Vertical(classes="card"):
            yield Label("API 凭证状态（只读，不显示任何明文）")
            yield Static("", id="env-status")

        yield Static("", id="settings-status", classes="status-line")

    # -- lifecycle ---------------------------------------------------------

    def on_mount(self) -> None:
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

        present = [name for name in ENV_KEYS if os.environ.get(name)]
        missing = [name for name in ENV_KEYS if not os.environ.get(name)]
        self.query_one("#env-status", Static).update(
            "已通过环境变量配置：%s\n未配置：%s\n（值不会显示，也不会写入配置文件）"
            % (", ".join(present) or "无", ", ".join(missing) or "无"))

    def set_status(self, message: str, ok: bool) -> None:
        widget = self.query_one("#settings-status", Static)
        widget.update(("✅ " if ok else "⚠️ ") + message)
        widget.set_class(ok, "status-ok")
        widget.set_class(not ok, "status-error")

    # -- actions -----------------------------------------------------------

    def apply_settings(self) -> tuple:
        from ..portable import PortableConfig

        def number(widget_id, cast=int, allow_blank=False):
            raw = self.query_one(widget_id, Input).value.strip()
            if not raw:
                if allow_blank:
                    return None
                raise ValueError("请填写 %s" % widget_id)
            return cast(raw)

        try:
            config = PortableConfig(
                temp_max_bytes=max(1, number("#temp-max-input")) * MB,
                temp_max_age_days=max(1, number("#temp-age-input")),
                temp_single_file_max_bytes=(None if not self.query_one("#single-max-input",
                                                                       Input).value.strip()
                                            else max(1, number("#single-max-input")) * MB),
                legacy_part_max_age_hours=max(1, number("#legacy-hours-input")),
                source_order=[part.strip() for part in
                              self.query_one("#source-order-input", Input).value.split(",")
                              if part.strip()] or ["openalex"],
            )
        except ValueError as exc:
            self.set_status("配置无效：%s" % exc, False)
            return False, str(exc)

        ok, message = self.app.save_settings(config)
        self.set_status(message, ok)
        return ok, message

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "switch-root":
            new_root = self.query_one("#root-input", Input).value.strip()
            ok, message = self.app.switch_portable_root(new_root)
            self.set_status(message, ok)
            if ok:
                self.sync_from_app()
        elif event.button.id == "add-library":
            ok, message = self.app.register_library(
                self.query_one("#lib-id-input", Input).value.strip(),
                self.query_one("#lib-name-input", Input).value.strip(),
                self.query_one("#lib-path-input", Input).value.strip())
            self.set_status(message, ok)
        elif event.button.id == "save-settings":
            self.apply_settings()
