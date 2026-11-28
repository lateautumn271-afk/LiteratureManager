"""Textual 工作台外壳：v2.0 统一 6 页签，便携根感知，启动零外网。

页签顺序就是真实工作流顺序（Q7 信息架构）：先确认「这是哪篇文献」，再决定
「要不要下载、下到哪」，然后才是「看库里有什么」「处理没搞定的」「调参数」
「查说明书」。

启动约束（不可协商）：
    * `on_mount()` 只做本地文件操作——初始化 7 个子目录、打开数据库、把 DOFE
      的 config/cache/logs 收编进同一便携根；**绝不**发起任何网络请求，也不做
      阻塞式 GROBID 探测。联网只发生在用户点按钮之后。
    * 默认便携根是 EXE 同级目录（`default_portable_root()`），绝不写 AppData。
    * 关闭时必须释放 `.litman.lock`，否则同一目录第二次启动会被 E_DB_LOCKED 拦住。
"""

from __future__ import annotations

import atexit
import sys
import threading
import weakref
from pathlib import Path

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Footer, Header, Static, TabbedContent, TabPane

from ..db import Database, DatabaseError
from ..discovery import BibRecord, bind_portable_paths
from ..portable import (
    PortableConfig, PortableError, init_portable_root, load_config, save_config,
)
from ..runtime_log import write_runtime_log
from .acquisition_view import AcquisitionView
from .discovery_view import DiscoveryView
from .explorer import Explorer
from .help_view import HelpView
from .review_report_view import ReviewReportView
from .settings_view import SettingsView

# 稳定页签 ID：既做 TabPane 的 id，也是 `action_tab()` 的目标值。
TABS = (
    "pane-discover",   # 1 引文与 DOI
    "pane-acquire",    # 2 下载与校验
    "pane-library",    # 3 文献库
    "pane-review",     # 4 待核实与报告
    "pane-settings",   # 5 设置
    "pane-help",       # 6 帮助
)

TAB_TITLES = (
    "1 引文与 DOI",
    "2 下载与校验",
    "3 文献库",
    "4 待核实与报告",
    "5 设置",
    "6 帮助",
)

TAB_LABELS = ("引文与 DOI", "下载与校验", "文献库", "待核实与报告", "设置", "帮助")

# --------------------------------------------------------------------------- #
# 关窗兜底：Textual 的 on_unmount 在用户点终端右上角 × 时根本不会跑，
# .litman.lock 就会留在磁盘上。这里挂 atexit + Windows 控制台事件处理器，
# 尽量在进程消失前把 SQLite 连接关掉、把锁删掉。
# --------------------------------------------------------------------------- #
_APPS: "weakref.WeakSet[LitmanApp]" = weakref.WeakSet()
_EXIT_GUARD = threading.Lock()
_EXIT_STATE = {"registered": False, "handler": None}


def _close_all_databases() -> None:
    try:
        with _EXIT_GUARD:
            apps = list(_APPS)
    except Exception:  # noqa: BLE001 - 解释器关闭阶段什么都可能已经拆了
        return
    for app in apps:
        try:
            app.shutdown_database()
        except Exception:  # noqa: BLE001
            pass


def _install_console_handler() -> None:
    """Windows 上 CTRL_CLOSE_EVENT 走这条路；注册失败就算了，不影响功能。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        prototype = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_uint)

        def _handler(_ctrl_type):
            _close_all_databases()
            return False        # 交给默认处理器继续终止进程

        handler = prototype(_handler)
        if ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True):
            _EXIT_STATE["handler"] = handler     # 必须留引用，否则会被 GC 掉
    except Exception:  # noqa: BLE001 - 没有控制台/受限环境，忽略
        pass


def _register_exit_hooks(app) -> None:
    try:
        with _EXIT_GUARD:
            _APPS.add(app)
            first = not _EXIT_STATE["registered"]
            if first:
                _EXIT_STATE["registered"] = True
    except Exception:  # noqa: BLE001
        return
    if first:
        atexit.register(_close_all_databases)
        _install_console_handler()


class LitmanApp(App):
    """LiteratureManager v2.1 工作台：DOFE 发现 + LM 下载/校验/归档一体化。"""

    CSS_PATH = "workbench.tcss"
    TITLE = "LiteratureManager v2.1 工作台"
    SUB_TITLE = "引文 → 确认 DOI → 合法 OA 多源 → 全库短路/下载/双重校验/自动归类"

    # 数字键 1–6 只在「焦点不在输入框」时切页签：用户在 Input 里打 DOI 时，
    # 数字必须进输入框而不是跳页。启动不自动抢焦点，所以一进来就能按数字切页。
    AUTO_FOCUS = None

    BINDINGS = [
        Binding("q", "quit", "退出"),
        Binding("1", "tab('pane-discover')", TAB_LABELS[0]),
        Binding("2", "tab('pane-acquire')", TAB_LABELS[1]),
        Binding("3", "tab('pane-library')", TAB_LABELS[2]),
        Binding("4", "tab('pane-review')", TAB_LABELS[3]),
        Binding("5", "tab('pane-settings')", TAB_LABELS[4]),
        Binding("6", "tab('pane-help')", TAB_LABELS[5]),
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

        # -- 跨页签工作流状态（也是 headless Pilot 测试的观察窗口） --------
        self.pending_bib_records: list = []       # 页签 1 → 页签 2 的待处理队列
        self.last_discovery_result = None         # 页签 1 的最近一次发现结果
        self.last_pipeline_result = None          # 页签 2 的最近一次执行结果
        self.selected_review_doi: str | None = None    # 页签 4 → 页签 2 救援导入
        self.selected_review_title: str = ""
        self.selected_review_author: str = ""
        self._target_library_id: str | None = None

        # **全局作业锁**：页签 1（一键无人值守）与页签 2（执行队列）共用。
        # 两个页签各自 busy 只能挡住自己，挡不住"另一个页签再起一个作业"——
        # 那正是同一批 44 条被并发跑两遍、互相抢临时槽与归档路径的根因。
        self.pipeline_busy: bool = False
        self.pipeline_busy_note: str = ""

    # -- lifecycle ---------------------------------------------------------

    def on_mount(self) -> None:
        _register_exit_hooks(self)
        self._open()
        self.refresh_all()

    def _open(self) -> bool:
        """Open (or re-open) the portable root. Returns success.

        只读本地文件、建目录、开库、绑定 DOFE 存储——没有一步会联网。

        分成两段是刻意的：**即使数据库被别的实例锁住**，`paths` 与 `config` 也要
        先赋上。否则设置页只会说"便携目录尚未初始化"，用户永远看不到真正的原因
        （E_DB_LOCKED），也看不到自己已经保存过的 workflow_mode / proxy_url。
        """
        self.startup_error = None
        previous_database = self.database

        # -- 第一段：便携根 + 配置 + DOFE 存储收编（不依赖数据库） ----------
        try:
            paths = init_portable_root(self.portable_root)
        except PortableError as exc:
            self.startup_error = "%s：%s" % (exc.code, exc.detail)
            write_runtime_log(self.portable_root, "ERROR", "portable_root_failed",
                              self.startup_error)
            return False
        self.paths = paths
        try:
            self.config = load_config(paths)
        except PortableError as exc:
            # 配置读不出来不等于便携根不可用：留默认值，把原因记下来。
            self.config = PortableConfig()
            self.startup_error = "%s：%s" % (exc.code, exc.detail)
        # DOFE 的 config/dofe_settings.json、cache/dofe_metadata.json、
        # logs/dofe_technical.log 全部收编进这个便携根；不存在 .doi_finder_data/。
        try:
            bind_portable_paths(paths)
        except OSError as exc:  # 子目录不可写时不能让界面直接崩掉
            self.startup_error = "E_DOFE_STORAGE：%s" % exc

        # -- 第二段：数据库（可能被锁） -------------------------------------
        try:
            database = Database(paths.root)
        except DatabaseError as exc:
            self.startup_error = "%s：%s" % (exc.code, exc.detail)
            self.database = previous_database if previous_database is not None else None
            write_runtime_log(paths, "ERROR", "database_open_failed", self.startup_error)
            return False

        self.database = database
        if getattr(database, "recovered_stale_lock", None):
            write_runtime_log(paths, "WARN", "stale_lock_recovered",
                              database.recovered_stale_lock)
        libraries = database.list_libraries()
        self.library_root = libraries[0]["root_path"] if libraries else None
        self._target_library_id = libraries[0]["id"] if libraries else None
        write_runtime_log(paths, "INFO", "database_opened",
                          "libraries=%d root=%s" % (len(libraries), paths.root))
        return True

    def retry_open_db(self) -> tuple:
        """启动横幅上的「重试打开数据库」：只重开数据库，不动便携根。"""
        if self.database is not None:
            return True, "数据库已打开，无需重试"
        ok = self._open()
        self.refresh_all()
        if ok:
            message = "数据库已重新打开：%s" % self.portable_root
            write_runtime_log(self.paths or self.portable_root, "INFO", "database_retry_ok",
                              message)
            return True, message
        message = self.startup_error or "仍然无法打开数据库"
        write_runtime_log(self.paths or self.portable_root, "ERROR", "database_retry_failed",
                          message)
        return False, message

    def shutdown_database(self) -> None:
        """幂等地关库放锁；`on_unmount`、`atexit`、控制台事件处理器共用。"""
        database = self.database
        self.database = None
        if database is not None:
            try:
                database.close()      # 释放 .litman.lock
            except Exception:  # noqa: BLE001 - 退出路径上不能再抛
                pass

    def on_unmount(self) -> None:
        self.shutdown_database()

    # -- compose -----------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        # 启动错误横幅：全页签可见。正常时 display:none，出错时把精确错误码摊开，
        # 而不是让用户去设置页猜"便携目录尚未初始化"。
        with Horizontal(id="startup-banner"):
            yield Static("", id="startup-banner-text")
            yield Button("重试打开数据库", id="retry-open-db", variant="warning")
        with TabbedContent(initial=TABS[0]):
            with TabPane(TAB_TITLES[0], id=TABS[0]):
                yield DiscoveryView(id="pane-discovery-view")
            with TabPane(TAB_TITLES[1], id=TABS[1]):
                yield AcquisitionView(None, id="pane-acquisition")
            with TabPane(TAB_TITLES[2], id=TABS[2]):
                with Vertical(classes="pane"):
                    yield Explorer(None, id="pane-explorer")
            with TabPane(TAB_TITLES[3], id=TABS[3]):
                yield ReviewReportView(id="pane-review-view")
            with TabPane(TAB_TITLES[4], id=TABS[4]):
                yield SettingsView(id="pane-settings-view")
            with TabPane(TAB_TITLES[5], id=TABS[5]):
                yield HelpView(id="pane-help-view")
        yield Footer()

    def on_button_pressed(self, event) -> None:
        if event.button.id == "retry-open-db":
            ok, message = self.retry_open_db()
            self.notify(message, severity="information" if ok else "error")

    def on_tabbed_content_tab_activated(self, event) -> None:
        """切到「3 文献库」时才让 Explorer 去后台扫盘——用户停在页签 2 时绝不扫。"""
        if event.tabbed_content is None or event.pane.id != TABS[2]:
            return
        view = self._view("#pane-explorer", Explorer)
        if view is not None:
            view.request_listing()

    def _refresh_banner(self) -> None:
        """按 `startup_error` 显示/隐藏横幅；没有错误就彻底不占屏幕。"""
        try:
            banner = self.query_one("#startup-banner", Horizontal)
            text = self.query_one("#startup-banner-text", Static)
        except Exception:  # noqa: BLE001 - 尚未 compose
            return
        message = self.startup_error or ""
        if message and self.database is None:
            text.update("启动未完成 — %s\n数据库当前不可用；下方各页签只读展示，"
                        "修复后点右侧按钮重试。" % message)
            banner.display = True
        elif message:
            text.update("启动告警 — %s" % message)
            banner.display = True
        else:
            text.update("")
            banner.display = False

    # -- refresh -----------------------------------------------------------

    def refresh_all(self) -> None:
        self._refresh_banner()
        for method in (self._refresh_discovery, self._refresh_acquisition,
                       self._refresh_explorer, self._refresh_review,
                       self._refresh_settings):
            method()

    def libraries(self) -> list:
        if self.database is None:
            return []
        try:
            return self.database.list_libraries()
        except DatabaseError:
            return []

    @property
    def target_library_id(self) -> str | None:
        return self._target_library_id

    def set_target_library(self, library_id: str | None) -> None:
        """切换目标学科库。

        **短路**：值没变就直接返回。否则页签 2 的下拉框回写会再次触发
        `Select.Changed` → 回到这里 → 又刷新下拉框，形成无限递归（v2.0.0 实机
        卡死的根因）。这里只更新状态与 Explorer 的懒标记，**绝不同步扫盘**。
        """
        wanted = library_id or None
        if wanted == self._target_library_id:
            return
        self._target_library_id = wanted
        if wanted:
            row = self.database.get_library(wanted) if self.database else None
            if row is not None:
                self.library_root = row["root_path"]
        self._refresh_explorer()

    def _view(self, selector: str, expected):
        try:
            return self.query_one(selector, expected)
        except Exception:  # noqa: BLE001 - 尚未挂载 / 页签已被卸载
            return None

    # -- 全局作业锁 --------------------------------------------------------

    def set_pipeline_busy(self, busy: bool, note: str = "") -> None:
        """切换"有批次作业在跑"的全局状态，并让页签 1 / 2 同步置灰按钮。

        这是**唯一**的并发入口：任一页签开始跑批前必须先把这里置为 True，
        另一个页签再点就会被拒。锁的所有权仍由发起方负责在 finally 里释放。
        """
        self.pipeline_busy = bool(busy)
        self.pipeline_busy_note = (note or "") if busy else ""
        for selector, expected in (("#pane-discovery-view", DiscoveryView),
                                   ("#pane-acquisition", AcquisitionView)):
            view = self._view(selector, expected)
            if view is None:
                continue
            handler = getattr(view, "apply_pipeline_busy", None)
            if callable(handler):
                try:
                    handler(self.pipeline_busy, self.pipeline_busy_note)
                except Exception:  # noqa: BLE001 - 界面细节不得反噬作业锁
                    pass

    def pipeline_busy_reason(self) -> str:
        """给"另一个页签正在跑"的拒绝提示用的一句话。"""
        return ("已有批次作业在运行中（%s），请等它结束再启动第二个。"
                % (self.pipeline_busy_note or "其它页签"))

    def _refresh_discovery(self) -> None:
        view = self._view("#pane-discovery-view", DiscoveryView)
        if view is not None:
            view.sync_from_app()

    def _refresh_acquisition(self) -> None:
        view = self._view("#pane-acquisition", AcquisitionView)
        if view is not None:
            view.sync_from_app()

    def _refresh_explorer(self) -> None:
        view = self._view("#pane-explorer", Explorer)
        if view is not None:
            view.sync_from_app()

    def _refresh_review(self) -> None:
        view = self._view("#pane-review-view", ReviewReportView)
        if view is not None:
            view.sync_from_app()

    def _refresh_settings(self) -> None:
        view = self._view("#pane-settings-view", SettingsView)
        if view is not None:
            view.sync_from_app()

    # -- 跨页签工作流 ------------------------------------------------------

    def push_confirmed_records(self, records) -> tuple:
        """页签 1 → 页签 2：把已确认 `BibRecord` 放进待执行队列（按 DOI 去重）。"""
        existing = {r.doi for r in self.pending_bib_records if r.doi}
        added, skipped = [], 0
        for record in records:
            if not isinstance(record, BibRecord) or not record.is_confirmed:
                skipped += 1
                continue
            if not record.doi:
                skipped += 1           # 没有 DOI 就没有下载链，明确跳过而不是硬塞
                continue
            if record.doi in existing:
                skipped += 1
                continue
            existing.add(record.doi)
            added.append(record)
        self.pending_bib_records.extend(added)
        self._refresh_acquisition()
        self._refresh_review()
        self.action_tab(TABS[1])
        return len(added), skipped

    def clear_pending_records(self) -> None:
        self.pending_bib_records = []
        self._refresh_acquisition()
        self._refresh_review()

    def record_discovery_result(self, result) -> None:
        self.last_discovery_result = result
        self._refresh_review()

    def record_pipeline_result(self, result) -> None:
        self.last_pipeline_result = result
        self._refresh_acquisition()
        self._refresh_review()

    def select_review_entry(self, doi: str | None, title: str = "",
                            author: str = "") -> None:
        """页签 4 选中一条待核实条目 → 供页签 2 的人工救援导入带出 DOI / 作者。"""
        self.selected_review_doi = doi or None
        self.selected_review_title = title or ""
        self.selected_review_author = author or ""
        self._refresh_acquisition()

    def latest_job_id(self) -> int | None:
        """最近一次作业：优先用刚跑完的，其次查库（重启后仍可导出）。"""
        if self.last_pipeline_result is not None and self.last_pipeline_result.job_id:
            return int(self.last_pipeline_result.job_id)
        if self.database is None:
            return None
        try:
            row = self.database._conn.execute(
                "SELECT MAX(id) AS id FROM jobs").fetchone()
        except Exception:  # noqa: BLE001 - 只读查询失败不该炸界面
            return None
        return int(row["id"]) if row is not None and row["id"] is not None else None

    # -- actions used by the settings tab ----------------------------------

    def _db_unavailable_message(self) -> str:
        """数据库没打开时，把**真正的原因**带出来，而不是笼统的「未打开」。"""
        if self.startup_error:
            return "数据库未打开（%s）" % self.startup_error
        return "数据库未打开（原因未知，请查看 %s）" % (
            "logs/litman.log" if self.paths is not None else "启动横幅")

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
            message = "切换失败：%s" % (self.startup_error or "未知原因")
            write_runtime_log(previous, "ERROR", "switch_portable_root_failed",
                              "%s -> %s：%s" % (previous, target, message))
            self.portable_root = previous
            self._open()                   # try to restore the old, working root
            self.refresh_all()
            return False, message
        write_runtime_log(self.paths or target, "INFO", "switch_portable_root",
                          "%s -> %s" % (previous, self.portable_root))
        if self.startup_error:
            self.refresh_all()
            return False, self.startup_error
        self.refresh_all()
        return True, "已切换到 %s（已初始化 7 个子目录并打开新数据库）" % self.portable_root

    def register_library(self, library_id: str, name: str, path: str) -> tuple:
        if self.database is None:
            message = self._db_unavailable_message()
            write_runtime_log(self.paths or self.portable_root, "ERROR",
                              "register_library_no_db", message)
            return False, message
        if not library_id or not name or not path:
            return False, "库 ID、名称、路径都必须填写"
        target = Path(path).expanduser()
        if not target.is_dir():
            return False, "路径不存在或不是文件夹：%s" % target
        try:
            self.database.register_library(library_id, name, str(target.resolve()))
        except DatabaseError as exc:
            write_runtime_log(self.paths or self.portable_root, "ERROR",
                              "register_library_failed", "%s：%s" % (exc.code, exc.detail))
            return False, "%s：%s" % (exc.code, exc.detail)
        self.library_root = str(target.resolve())
        if not self._target_library_id:
            self._target_library_id = library_id
        write_runtime_log(self.paths or self.portable_root, "INFO", "library_registered",
                          "%s -> %s" % (library_id, target))
        self.refresh_all()
        return True, "已登记学科库 %s → %s（未改动其中任何文件）" % (name, target)

    def save_settings(self, config: PortableConfig) -> tuple:
        if self.paths is None:
            return False, "便携目录尚未初始化（%s）" % (self.startup_error or "原因未知")
        try:
            save_config(self.paths, config)
        except PortableError as exc:
            write_runtime_log(self.paths, "ERROR", "save_settings_failed",
                              "%s：%s" % (exc.code, exc.detail))
            return False, "%s：%s" % (exc.code, exc.detail)
        self.config = config
        write_runtime_log(self.paths, "INFO", "settings_saved",
                          "workflow_mode=%s proxy=%s"
                          % (getattr(config, "workflow_mode", ""),
                             "set" if getattr(config, "proxy_url", None) else "none"))
        self._refresh_discovery()
        self._refresh_acquisition()
        self._refresh_explorer()
        return True, "设置已保存到 %s" % self.paths.settings

    def action_tab(self, tab_id: str) -> None:
        if tab_id not in TABS:
            return
        try:
            self.query_one(TabbedContent).active = tab_id
        except Exception:  # noqa: BLE001 - 尚未 compose
            return
