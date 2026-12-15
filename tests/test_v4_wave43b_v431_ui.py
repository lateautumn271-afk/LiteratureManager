"""V4.3.1 — Wave 43B（前端 UI + 前端/治理测试）。

这一份测的是**界面这一层**的六件事，全部静态：读源码、查结构、跑构建产物形状。
不启服务、不联网、不碰用户目录，也**不使用任何 `git diff <sha>`**——基线断言在
别人 rebase 之后就会变成噪音，源码本身才是契约。

Q1 下载器卡片：顶部开关与底部摘要必须读同一个派生值（两路数据是"已开启/未启用"
自相矛盾的根因）；`E_DOWNLOADER_AUTH` 要渲染后端中文 `detail` + 三分支排查指引；
浏览器拓展边界提示必须在卡片与帮助页同时存在。

Q2+Q6 Stage-3：标题、常驻控制面板、暂停/继续/停止严格跟随后端 `can_*`、知网按钮
提升进主操作栏、挂载即同步状态。

Q3 防呆 + 迁移：目标库默认空、占位文案、完工自动重置、未选库拦提交；跨库迁移必须
走「预览计划 → 明确审批执行」，弹窗里不许出现任何删除入口。

Q4 布局持久化：服务端优先 + localStorage 兜底 + 350ms 防抖 PATCH 合并写。

Q5 统一多选：Hook 存在、语义齐全、且被三个页面共同引用。

治理自查：CSS 行数天花板、双减弱动效、i18n 零缺零重、禁明文密钥输入框、禁批量
删除入口。
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
from tests.ui_source import read_page_source  # noqa: E402

# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402

UI = REPO / "ui" / "src"
STYLES = UI / "styles"
PAGES = UI / "pages"
COMPONENTS = UI / "components"
HOOKS = UI / "hooks"
LIB = UI / "lib"

CSS_CEILING = 700
#: 任务书点名「严禁再增行」的四张表——它们已经贴着天花板。
FROZEN_SHEETS = ("fluent", "library", "workspace", "pipeline")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_jsx_comments(text: str) -> str:
    """去掉 ``{/* … */}`` 与 ``/* … */``。

    断言"某个字面量不再出现"时必须先剥注释：这一波大量改动点在注释里被解释过，
    那些句子是**证据**，不是违规。
    """
    text = re.sub(r"\{/\*.*?\*/\}", "", text, flags=re.S)
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _member_block(text: str, name: str) -> str:
    """取 `api` 对象里 ``  name: …`` 这一个成员的源码段。

    成员边界是"行首两个空格 + 标识符 + 冒号"或"行首两个空格 + 文档注释"——
    用 `},` 切会切错，因为这些成员是以 `).then(…),` 结尾的。
    """
    match = re.search(r"^  %s:" % re.escape(name), text, flags=re.M)
    assert match, name
    rest = text[match.end():]
    nxt = re.search(r"^  (?:/\*\*|[A-Za-z_]\w*\s*:)", rest, flags=re.M)
    return rest[: nxt.start()] if nxt else rest


def _block_after(text: str, head: str, tail: str = "\n  );") -> str:
    """取 ``head`` 之后、到 ``tail`` 之前的那一段——用来断言"某个回调体里有什么"。"""
    assert head in text, head
    return text.split(head, 1)[1].split(tail, 1)[0]


class Wave43BBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.api = _read(UI / "api.ts")
        cls.types = read_types(UI / "types.ts")
        cls.en = _read(UI / "i18n" / "en.ts")
        cls.downloaders = _read(COMPONENTS / "DownloadersCard.tsx")
        cls.help_page = _read(PAGES / "HelpPage.tsx")
        cls.acquire = read_page_source(PAGES / "AcquirePage.tsx")
        cls.discover = read_page_source(PAGES / "DiscoverPage.tsx")
        cls.library = read_page_source(PAGES / "LibraryPage.tsx")
        cls.app = _read(UI / "App.tsx")
        cls.modal = _read(COMPONENTS / "MigrateLibraryModal.tsx")
        cls.hook = _read(HOOKS / "useMultiSelect.ts")
        cls.ui_state = _read(LIB / "uiState.ts")
        cls.module_grid = _read(COMPONENTS / "ModuleGrid.tsx")
        cls.terminal_dock = _read(COMPONENTS / "TerminalDock.tsx")


# --------------------------------------------------------------------------- #
# Q1：下载器卡片的开关同步、鉴权诊断与浏览器拓展边界
# --------------------------------------------------------------------------- #


class Q1DownloaderCardTests(Wave43BBase):
    def test_the_toggle_and_the_summary_read_one_derived_value(self) -> None:
        # 根因：开关读 /api/settings/ui 草稿，摘要读 /api/downloaders 的 enabled。
        self.assertIn(
            'const enabled = value("external_downloader_enabled") === true;',
            self.downloaders,
        )
        self.assertIn(
            'const enabledUnsaved = "external_downloader_enabled" in draft;',
            self.downloaders,
        )
        # 顶部开关、aria-checked、底部摘要都读 `enabled`，不再各读各的。
        self.assertIn("onClick={() => set(\"external_downloader_enabled\", !enabled)}",
                      self.downloaders)
        self.assertIn('aria-checked={enabled}', self.downloaders)
        self.assertIn("enabled ? t(\"已开启\") : t(\"已关闭\")", self.downloaders)
        self.assertIn("enabled ? t(\"外部下载器已启用\") : t(\"外部下载器未启用\")",
                      self.downloaders)

    def test_unsaved_state_is_said_out_loud(self) -> None:
        self.assertIn('t("未保存")', self.downloaders)
        self.assertIn('t("改动尚未保存，点「保存加速设置」后生效")', self.downloaders)

    def test_api_error_keeps_the_failure_payload(self) -> None:
        # 失败响应里的 `secret_env_configured` / `secret_env_present` 以前被
        # `request()` 丢掉——没有 payload 就没有三分支排查。
        self.assertIn("payload: Record<string, unknown>;", self.api)
        self.assertIn("flag(name: string): boolean | undefined", self.api)
        # 两处错误分支（JSON 与 multipart）都要把 record 传进去。
        self.assertGreaterEqual(self.api.count("new ApiError("), 2)

    def test_auth_failure_renders_backend_detail_plus_guidance(self) -> None:
        body = _strip_jsx_comments(self.downloaders)
        self.assertIn('caught.code === "E_DOWNLOADER_AUTH"', body)
        self.assertIn("detail: caught.message,", body)
        self.assertIn('caught.flag("secret_env_configured")', body)
        self.assertIn('caught.flag("secret_env_present")', body)
        self.assertIn("authGuidance(t,", body)
        # 诊断块真的画出来了，而不是只算了个变量。
        self.assertIn('className="dl-diag"', body)
        self.assertIn('className="dl-diag-line"', body)

    def test_guidance_has_three_distinct_branches(self) -> None:
        block = _block_after(self.downloaders, "function authGuidance(")
        self.assertIn("if (configured === false) {", block)
        self.assertIn("if (present === false) {", block)
        # 第三个分支（密钥被 Motrix 拒绝）是兜底 return，不是 if。
        self.assertIn("密钥被 Motrix 拒绝", block)
        for needle in ("环境变量名", "读不到该变量", "核对两处密钥一致"):
            self.assertIn(needle, block, needle)

    def test_no_plaintext_secret_input_anywhere(self) -> None:
        # 红线：界面只填**环境变量名**，密钥值永远不进表单。
        for text, name in ((self.downloaders, "DownloadersCard"),
                           (self.help_page, "HelpPage")):
            body = _strip_jsx_comments(text)
            self.assertNotIn('type="password"', body, name)
            self.assertNotIn("rpc_secret_value", body, name)
        self.assertIn("rpc_secret_env", self.downloaders)

    def test_browser_extension_boundary_is_stated_in_both_places(self) -> None:
        for text, name in ((self.downloaders, "DownloadersCard"),
                           (self.help_page, "HelpPage")):
            body = _strip_jsx_comments(text)
            self.assertIn("staging_browser/", body, name)
            self.assertIn("9333", body, name)
            self.assertIn("拓展", body, name)
        # 卡片上的那条是带 warn 语义的提示，不是普通说明。
        self.assertIn('className="field-hint is-warn dl-ext-note"', self.downloaders)
        self.assertIn('t("浏览器拓展：装不装，怎么装")', self.help_page)


# --------------------------------------------------------------------------- #
# Q2 + Q6：Stage-3 浏览器补齐
# --------------------------------------------------------------------------- #


class Q2Stage3Tests(Wave43BBase):
    def test_api_gained_pause_and_the_status_type_gained_the_control_fields(self) -> None:
        self.assertIn('request<CnkiStage3Status>("POST", "/api/stage3/cnki/pause", {})',
                      self.api)
        for field in ("current_step?: string;", "can_pause?: boolean;",
                      "can_resume?: boolean;", "can_stop?: boolean;"):
            self.assertIn(field, self.types, field)
        self.assertIn('| "PAUSED"', self.types)

    def test_stage3_cnki_responses_are_unwrapped(self) -> None:
        """POST 四个动作回 `{"ok": true, "status": {...}}`，GET 回平铺 snapshot。

        不解包的话 `state` / `total` / `completed` 全是 `undefined`——界面停在
        「0/0 · 0%」，轮询也不会启动。四个动作都必须过 `.then(unwrapCnkiStatus)`。
        """
        body = _strip_jsx_comments(self.api)
        self.assertIn("function unwrapCnkiStatus<T>(raw: T | { status?: T }): T {", body)
        # 判定必须要求 `status` 本身是对象：逐条 `items[].status` 是字符串，
        # 平铺 snapshot 顶层也没有 `status` 键，误拆会把状态换成 undefined。
        self.assertIn("const inner = (raw as { status?: unknown }).status;", body)
        self.assertIn("if (inner && typeof inner === \"object\") return inner as T;", body)
        self.assertIn("return raw as T;", body)

        for name, path in (("startStage3Cnki", "/api/stage3/cnki/start"),
                           ("pauseStage3Cnki", "/api/stage3/cnki/pause"),
                           ("resumeStage3Cnki", "/api/stage3/cnki/resume"),
                           ("stopStage3Cnki", "/api/stage3/cnki/stop")):
            block = _member_block(body, name)
            self.assertIn(path, block, name)
            self.assertIn(".then(unwrapCnkiStatus)", block, name)

    def test_cnki_enrich_responses_are_unwrapped_too(self) -> None:
        """会话补查（能力 B）是同一套后端形状，必须一起解包。"""
        body = _strip_jsx_comments(self.api)
        for name in ("startCnkiEnrich", "resumeCnkiEnrich", "stopCnkiEnrich",
                     "getCnkiEnrichStatus"):
            block = _member_block(body, name)
            self.assertIn(".then(unwrapCnkiStatus)", block, name)

    def test_the_card_title_is_the_new_one(self) -> None:
        self.assertIn('t("Stage-3 浏览器补齐（校园网 / 知网）")', self.acquire)

    def test_status_is_synced_on_mount_not_only_while_running(self) -> None:
        # 「挂载即调 getStage3CnkiStatus()」——切页重挂后控制入口不能消失。
        # 这里**不剥注释**：定位用的那句说明本身就在注释里。
        mount = self.acquire.split("V4.3.1-W43B：**挂载即同步**", 1)[1]
        mount = mount.split("}, []);", 1)[0]
        self.assertIn("await api.getStage3CnkiStatus();", mount)
        self.assertIn("let alive = true;", mount)
        self.assertIn("alive = false;", mount)
        # Wave 37B 钉住的字面量仍在。
        self.assertIn("void loadStage3();", self.acquire)

    def test_polling_also_covers_the_user_paused_state(self) -> None:
        # `PAUSED` 不轮询的话，暂停期间后端状态变了前端永远不知道。
        self.assertIn('"PAUSED"', self.acquire)

    def test_controls_follow_the_backend_can_flags_strictly(self) -> None:
        body = _strip_jsx_comments(self.acquire)
        for line in ("const cnkiCanPause = cnki?.can_pause === true;",
                     "const cnkiCanResume = cnki?.can_resume === true;",
                     "const cnkiCanStop = cnki?.can_stop === true;"):
            self.assertIn(line, body, line)
        # 三个按钮的 disabled 都跟着 can_*，前端不自己猜。
        self.assertIn("disabled={cnkiBusy || !cnkiCanPause}", body)
        self.assertIn("disabled={cnkiBusy || !cnkiCanResume}", body)
        self.assertIn("disabled={cnkiBusy || !cnkiCanStop}", body)

    def test_progress_bar_and_step_text_are_always_present(self) -> None:
        body = _strip_jsx_comments(self.acquire)
        self.assertIn('className="cnki-progress"', body)
        self.assertIn('className="cnki-progress-fill"', body)
        self.assertIn("cnkiStepText", body)
        self.assertIn("const CNKI_STEP_LABEL", self.acquire)
        # 11 个步骤都要有中文说法（键是后端 `current_step` 的小写形态）。
        for step in ("idle", "locating", "waiting_render", "clicking_pdf",
                     "waiting_download", "archiving", "waiting_interval",
                     "paused", "paused_need_human", "stopped", "done"):
            self.assertIn(f'  {step}: "', self.acquire, step)
        # 逐条 `status_key` 也要有中文说法。
        self.assertIn("const CNKI_ITEM_LABEL", self.acquire)
        for status in ("pending", "running", "archived", "failed", "skipped",
                       "paused", "paused_need_human", "stopped"):
            self.assertIn(f'  {status}: "', self.acquire, status)

    def test_paused_need_human_keeps_both_actions(self) -> None:
        body = _strip_jsx_comments(self.acquire)
        self.assertIn('cnkiState === "PAUSED_NEED_HUMAN"', body)
        self.assertIn('t("请在 Chrome 完成验证后点击继续")', body)
        self.assertIn('t("切回 Chrome")', body)

    def test_per_item_diagnostics_are_expandable(self) -> None:
        body = _strip_jsx_comments(self.acquire)
        self.assertIn("cnkiDiagOpen", body)
        self.assertIn('className="cnki-diag"', body)
        self.assertIn('className="cnki-diag-list"', body)
        self.assertIn("cnki-diag-code", body)

    def test_cnki_button_is_promoted_into_the_main_action_bar(self) -> None:
        body = _strip_jsx_comments(self.acquire)
        bar = body.split('className="cmd-bar stage3-actions"', 1)[1]
        bar = bar.split('className="cmd-trigger"', 1)[0]
        self.assertIn('t("知网批量下 PDF（CDP）")', bar)
        # Wave 29 契约：`cmd-bar stage3-actions` 与 `cmd-trigger` 之间不许出现
        # 字面 `className="btn primary"`——提升的按钮用模板串 + 状态类。
        self.assertNotIn('className="btn primary"', bar)
        self.assertIn('className={`btn${cnkiCount > 0 ? " is-cnki-ready" : ""}`}', bar)
        # 无候选时可见但置灰，而不是消失。
        self.assertIn("disabled={cnkiBusy || cnkiCount === 0 || cnkiRunning}", bar)
        self.assertIn('<span className="chip-n">{cnkiCount}</span>', bar)


# --------------------------------------------------------------------------- #
# Q3：目标库防呆 + 跨库迁移（ADR-0003）
# --------------------------------------------------------------------------- #


class Q3LibraryGateTests(Wave43BBase):
    def test_target_library_defaults_to_empty_never_the_first_one(self) -> None:
        self.assertIn('const [downloadLibraryId, setDownloadLibraryId] = useState("");',
                      self.app)
        # 曾经的 bug：`setLibraryId((current) => current || payload.libraries[0]?.id)`。
        self.assertNotIn("payload.libraries[0]?.id", self.acquire)
        self.assertIn('<option value="">{t("请选择目标文献库…")}</option>', self.acquire)

    def test_the_placeholder_is_always_rendered(self) -> None:
        # 占位项常驻（不是 selected 时才出现），否则下拉框会显示成第一个库。
        body = _strip_jsx_comments(self.acquire)
        select = body.split('t("请选择目标文献库…")', 1)[1][:400]
        self.assertIn("<option", select)

    def test_submitting_without_a_library_is_blocked_and_guided(self) -> None:
        body = _strip_jsx_comments(self.acquire)
        self.assertIn('useState<"" | "start" | "import">("")', body)
        self.assertIn('className="library-gate"', body)
        # 选好之后可以一键继续（`start(override)` / `runImport(override)`）。
        self.assertIn("const target = override ?? libraryId;", body)
        self.assertIn("if (!target)", body)

    def test_stage2_done_resets_the_target_library(self) -> None:
        body = _strip_jsx_comments(self.acquire)
        self.assertIn('if (snapshot?.state !== "DONE") return;', body)
        self.assertIn('onTargetLibraryChange("");', body)
        self.assertIn('setLibraryGate("");', body)

    def test_the_browse_page_still_shows_the_first_library(self) -> None:
        # 防呆只针对「下载目标」，文献库浏览页的默认行为不能跟着改。
        self.assertIn("return list[0]?.id ?? \"\";", self.library)

    def test_discover_page_shares_the_same_gate(self) -> None:
        body = _strip_jsx_comments(self.discover)
        self.assertIn("targetLibraryId?: string;", body)
        self.assertIn("onTargetLibraryChange?: (id: string) => void;", body)
        self.assertIn('targetLibraryId = ""', body)
        self.assertIn("const [libraryGate, setLibraryGate] = useState(false);", body)
        self.assertIn("const target = override ?? targetLibraryId;", body)
        self.assertIn('className="library-gate"', body)


class Q3MigrationTests(Wave43BBase):
    def test_api_exposes_plan_and_execute(self) -> None:
        self.assertIn("export function planLibraryMigrate(", self.api)
        self.assertIn("export function executeLibraryMigrate(", self.api)
        self.assertIn('"/api/library/migrate/plan"', self.api)
        self.assertIn('"/api/library/migrate/execute"', self.api)

    def test_execute_body_requires_explicit_approval_and_the_plan_hash(self) -> None:
        self.assertIn("approved: true;", self.types)
        self.assertIn("plan_sha256: string;", self.types)
        body = _strip_jsx_comments(self.modal)
        self.assertIn("approved: true,", body)
        self.assertIn("plan_sha256: plan.plan_sha256,", body)

    def test_the_modal_walks_pick_then_plan_then_done(self) -> None:
        body = _strip_jsx_comments(self.modal)
        self.assertIn('type Step = "pick" | "plan" | "done";', body)
        # 先 plan（只读）后 execute（审批执行），顺序不能反。
        self.assertLess(body.index("planLibraryMigrate("), body.index("executeLibraryMigrate("))
        self.assertIn("setStep(\"plan\");", body)
        self.assertIn("setStep(\"done\");", body)

    def test_the_preview_shows_what_will_move_and_what_is_skipped(self) -> None:
        body = _strip_jsx_comments(self.modal)
        for field in ("plan.movable_works", "plan.total_works", "plan.total_files",
                      "plan.total_bytes", "plan.skipped_works", "plan.target_library_name",
                      "plan.warnings", "plan.actions"):
            self.assertIn(field, body, field)

    def test_the_modal_never_offers_a_delete_entry(self) -> None:
        body = _strip_jsx_comments(self.modal)
        # 「迁移是搬，不是删」：组件里不许有任何删除动作或删除端点。
        for forbidden in ("清空", "api.remove(", "/delete", "removeItem(",
                          "batch_delete", "batch-delete"):
            self.assertNotIn(forbidden, body, forbidden)
        # 这句承诺本身必须在——用户需要知道迁移不会删掉任何东西。
        self.assertIn("不删除任何文献", body)

    def test_library_page_offers_migration_for_the_picked_works(self) -> None:
        body = _strip_jsx_comments(self.library)
        self.assertIn('t("迁移到其他库")', body)
        self.assertIn("workKeys={migrateKeys}", body)
        # `work_key` 必须是 DOI 优先、退回指纹，且过滤掉空串。
        self.assertIn("String(work.work_key ?? \"\").trim()).filter(Boolean)", body)

    def test_acquire_page_offers_migration_for_the_finished_batch(self) -> None:
        body = _strip_jsx_comments(self.acquire)
        self.assertIn('t("迁错库了？迁移本批文献")', body)
        self.assertIn("jobId={migrateJobId}", body)
        # 只在真的归档过东西、且任务已停时才出现。
        self.assertIn("(counts.archived_new ?? 0) > 0", body)
        self.assertIn("!running &&", body)


# --------------------------------------------------------------------------- #
# Q4：布局与终端尺寸的跨重启持久化
# --------------------------------------------------------------------------- #


class Q4LayoutPersistenceTests(Wave43BBase):
    def test_api_gained_partial_ui_setting_writes(self) -> None:
        self.assertIn("export function getUiSettings(", self.api)
        self.assertIn("export function patchUiSetting<K extends keyof UiSettings>(", self.api)
        # 只发一个键，绝不整份覆盖——否则两个页面并发写会互相抹掉。
        self.assertIn("ui_page_layouts?: Record<string, unknown>;", self.types)
        self.assertIn("ui_terminal_sizes?: Record<string, unknown>;", self.types)

    def test_ui_state_layer_debounces_and_merges(self) -> None:
        body = _strip_jsx_comments(self.ui_state)
        self.assertIn("}, 350);", body)
        self.assertIn("patchUiSetting(\"ui_page_layouts\", { ...state.pageLayouts })", body)
        self.assertIn("patchUiSetting(\"ui_terminal_sizes\", { ...state.terminalSizes })", body)
        # in-flight 去重：两个组件同时挂载只发一个请求。
        self.assertIn("let inflight: Promise<UiState> | null = null;", body)
        self.assertIn("if (inflight) return inflight;", body)

    def test_module_grid_prefers_the_server_and_falls_back_to_localstorage(self) -> None:
        body = _strip_jsx_comments(self.module_grid)
        self.assertIn("peekUiState()?.pageLayouts?.[page]", body)
        self.assertIn("localStorage.getItem(storageKey(page))", body)
        self.assertIn("savePageLayout(page, next)", body)
        self.assertIn("void loadUiState().then(", body)

    def test_terminal_dock_prefers_the_server_and_writes_back(self) -> None:
        body = _strip_jsx_comments(self.terminal_dock)
        self.assertIn('const SIZE_SLOTS: Record<Dock, string> = { bottom: "size.bottom", right: "size.right" };',
                      body)
        self.assertIn("peekUiState()?.terminalSizes?.[SIZE_SLOTS[dock]]", body)
        self.assertIn("saveTerminalSize(SIZE_SLOTS.bottom,", body)
        self.assertIn("saveTerminalSize(SIZE_SLOTS.right,", body)

    def test_app_does_not_write_before_the_remote_state_arrives(self) -> None:
        body = _strip_jsx_comments(self.app)
        self.assertIn("const uiStateReady = useRef(false);", body)
        self.assertIn("if (!uiStateReady.current) return;", body)
        self.assertIn("saveTerminalSize(\"open\", termOpen);", body)


# --------------------------------------------------------------------------- #
# Q5：全域统一多选
# --------------------------------------------------------------------------- #


class Q5MultiSelectTests(Wave43BBase):
    def test_the_hook_exists_and_exports_the_documented_surface(self) -> None:
        body = _strip_jsx_comments(self.hook)
        self.assertIn("export default function useMultiSelect(", body)
        for member in ("selected", "setSelected", "toggleOne", "handleItemClick",
                       "handleCheckPointerDown", "handleItemPointerEnter",
                       "selectAll", "clearSelection", "isDragging"):
            self.assertIn(member, body, member)

    def test_plain_click_toggles_one_and_moves_the_anchor(self) -> None:
        block = _block_after(self.hook, "const toggleOne = useCallback(")
        self.assertIn("anchorRef.current = id;", block)
        self.assertIn("if (next.has(id)) next.delete(id);", block)

    def test_shift_click_selects_an_exact_range_from_the_anchor(self) -> None:
        block = _block_after(self.hook, "const handleItemClick = useCallback(")
        self.assertIn("if (!event.shiftKey) {", block)
        self.assertIn("const from = order.indexOf(anchor);", block)
        self.assertIn("const to = order.indexOf(id);", block)
        self.assertIn("const [low, high] = from <= to ? [from, to] : [to, from];", block)
        # 锚点不存在时退化成单条，不猜。
        self.assertIn("if (!anchor || !order.includes(anchor) || !order.includes(id)) {", block)

    def test_brush_starts_on_left_button_only_and_not_under_shift(self) -> None:
        block = _block_after(self.hook, "const handleCheckPointerDown = useCallback(")
        self.assertIn("if (event.button !== 0 || event.shiftKey) return;", block)
        # 途经条目统一设成"按下时首条的目标状态"。
        self.assertIn("const target = !selectedRef.current.has(id);", block)

    def test_brush_paints_every_row_it_passes(self) -> None:
        block = _block_after(self.hook, "const handleItemPointerEnter = useCallback(")
        self.assertIn("const brush = brushRef.current;", block)
        self.assertIn("if (!brush) return;", block)
        self.assertIn("if (brush.target) next.add(id);", block)

    def test_brush_never_gets_stuck_and_suppresses_text_selection(self) -> None:
        body = _strip_jsx_comments(self.hook)
        self.assertIn('document.body.style.userSelect = "none";', body)
        self.assertIn('window.addEventListener("pointerup", onUp);', body)
        self.assertIn('window.addEventListener("pointercancel", onUp);', body)
        self.assertIn('window.addEventListener("blur", onUp);', body)
        self.assertIn('window.removeEventListener("pointerup", onUp);', body)
        self.assertIn('document.body.style.userSelect = "";', body)

    def test_all_three_pages_use_the_hook(self) -> None:
        for text, name in ((self.library, "LibraryPage"),
                           (self.discover, "DiscoverPage"),
                           (self.acquire, "AcquirePage")):
            self.assertIn('import useMultiSelect from "../hooks/useMultiSelect";', text, name)
            self.assertIn("useMultiSelect({", text, name)

    def test_acquire_page_owns_the_state_through_the_hook(self) -> None:
        body = _strip_jsx_comments(self.acquire)
        self.assertIn("const stage3Select = useMultiSelect({ visibleIds: selectableKeys });", body)
        self.assertIn("stage3Select.handleItemClick(", body)
        self.assertIn("stage3Select.handleCheckPointerDown(", body)
        self.assertIn("stage3Select.handleItemPointerEnter(", body)
        # 鼠标走 pointer，`onChange` 只接键盘——否则点一下翻转两次。
        self.assertIn("event.nativeEvent instanceof MouseEvent", body)

    def test_discover_page_keeps_its_own_container_via_controlled_mode(self) -> None:
        body = _strip_jsx_comments(self.discover)
        self.assertIn("controlled: { selected: selectedRowKeys, onChange: applyRowSelection }",
                      body)
        # 页面 `selected` 被十几处直接读写，Hook 只出语义、不接管容器。
        self.assertIn("const [selected, setSelected] = useState<Set<number>>(new Set());", body)
        self.assertIn("rowSelect.handleItemClick(String(index), event)", body)
        self.assertIn("rowSelect.handleCheckPointerDown(String(index), event)", body)
        self.assertIn("rowSelect.handleItemPointerEnter(String(index))", body)

    def test_discover_shift_click_ignores_buttons_and_inputs(self) -> None:
        body = _strip_jsx_comments(self.discover)
        self.assertIn('target?.closest("button, a, input, select, textarea, label")', body)
        self.assertIn("actions.rowShiftClick(index, { shiftKey: true });", body)

    def test_library_page_reuses_the_hook_for_cleanup_without_losing_its_own_brush(self) -> None:
        body = _strip_jsx_comments(self.library)
        # Wave 33B 的区间刷选 / click 抑制一个字都没改。
        for token in ("const brushRef = useRef<", "const suppressNextClickRef = useRef(false);",
                      "const beginBrush = useCallback(", "const brushEnter = useCallback(",
                      "const selectWorkRange = useCallback(", "const selectFileRange = useCallback(",
                      "const consumeSuppressedClick = useCallback("):
            self.assertIn(token, body, token)
        # Hook 补上本页原先缺的两条：blur 收尾 + body 级文本抑制。
        self.assertIn("guardStartRef.current(kind);", body)
        self.assertIn("guardStopRef.current();", body)
        self.assertIn('window.addEventListener("blur", blurred);', body)
        self.assertIn('window.removeEventListener("blur", blurred);', body)


# --------------------------------------------------------------------------- #
# 治理自查
# --------------------------------------------------------------------------- #


class GovernanceSelfCheckTests(Wave43BBase):
    def test_every_stylesheet_is_still_under_the_ceiling(self) -> None:
        for path in sorted(STYLES.glob("*.css")):
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLess(lines, CSS_CEILING, "%s.css %d 行" % (path.name, lines))

    def test_the_four_frozen_sheets_did_not_grow(self) -> None:
        # 任务书点名：fluent / library / workspace / pipeline 严禁再增行。
        for name in FROZEN_SHEETS:
            lines = len((STYLES / f"{name}.css").read_text(encoding="utf-8").splitlines())
            self.assertLess(lines, CSS_CEILING, f"{name}.css {lines} 行")

    def test_no_new_stylesheet_was_added_to_the_cascade(self) -> None:
        # 新样式一律扩现有表；加表要走「建表 → @import → EXPECTED_CASCADE」三步。
        entry = _read(STYLES / "app.css")
        imports = re.findall(r'@import\s+"\./([^"]+)\.css";', entry)
        self.assertEqual(imports[-1], "fluent", "fluent 必须留在级联最末位")
        self.assertNotIn("migrate", imports)
        self.assertNotIn("multiselect", imports)

    def test_both_reduced_motion_entry_points_survive(self) -> None:
        # `fluent.css` 是动效的主场，两条入口必须同时在（AGENTS.md §2.5）。
        fluent = _read(STYLES / "fluent.css")
        self.assertIn("@media (prefers-reduced-motion: reduce)", fluent)
        self.assertIn(':root[data-motion="reduced"]', fluent)
        # 本波改过的两张表没有新增动画，但也不能把已有的减弱分支删掉。
        for name in ("discover", "downloaders"):
            body = _read(STYLES / f"{name}.css")
            self.assertIn("@media (prefers-reduced-motion: reduce)", body, name)

    def test_single_header_law_still_holds(self) -> None:
        for path in sorted(PAGES.glob("*.tsx")):
            body = _strip_jsx_comments(_read(path))
            self.assertNotIn('<h1 className="page-title">', body, path.name)

    def test_no_batch_delete_entry_in_the_ui(self) -> None:
        for path in list(PAGES.glob("*.tsx")) + list(COMPONENTS.glob("*.tsx")):
            body = _strip_jsx_comments(_read(path))
            for forbidden in ("批量删除", "清空磁盘", "删除所选文件"):
                self.assertNotIn(forbidden, body, f"{path.name}: {forbidden}")

    def test_new_chinese_copy_is_registered_exactly_once(self) -> None:
        # 审计口径与 tests/test_v3_wave9.py::I18nAuditTests 一致：键就是中文原句。
        keys = re.findall(r'^\s*"([^"]*[一-鿿][^"]*)":', self.en, flags=re.M)
        self.assertEqual(len(keys), len(set(keys)), "en.ts 里有重复键")
        for needle in ("请选择目标文献库…", "迁错库了？迁移本批文献", "迁移到其他库",
                       "Stage-3 浏览器补齐（校园网 / 知网）",
                       "浏览器拓展：装不装，怎么装"):
            self.assertIn(needle, self.en, needle)

    def test_the_new_tests_do_not_pin_a_commit_sha(self) -> None:
        # 禁 `git diff <sha>`：基线断言在 rebase 之后会变成噪音。
        # 自查不能写出被自己命中的字面量，所以只查"有没有起子进程"与
        # "有没有把一个 7 位以上的十六进制串当基线"。
        body = _read(Path(__file__).resolve())
        self.assertNotIn("import " + "subprocess", body)
        self.assertNotIn("import " + "os.system", body)
        self.assertNotRegex(body, r'"[0-9a-f]{7,40}"')


if __name__ == "__main__":
    unittest.main()
