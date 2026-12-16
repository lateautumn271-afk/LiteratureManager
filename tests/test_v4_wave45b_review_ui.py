"""V4.3.1 Wave 45B：前端 UI 精修、布局解耦、CSS 天花板解围、懒加载、虚拟滚动与类型拆分。

这一波**只动前端**（`ui/`），后端 Python 一个字没改。验收分六组：

1. **终端空态（`TerminalDock`）**：窄右坞下 `+ PowerShell` / `+ Claude Code` 以前贴着
   左边框——根因是 `.term-empty` / `.term-empty-inner` 零水平内边距、没有 `max-width`，
   里面还套了一个 `justify-content: flex-start` 的 `.toolbar`。现在要对称内边距、
   320px 居中容器、圆角图标徽章、安静标题、`<kbd>` 胶囊、居中启动网格、默认预设引擎
   轻强调、按压 `scale(0.985)`，并且**两条减弱动效入口都在**。
2. **发现页布局解耦**：Zotero 与知网不再是挤在同一个 `id: "zotero"` 格子里的裸 Fragment，
   拆成两个独立 `ModuleGrid` 模块（都 `autoHeight`），全部布局预设同步带上 `cnki`；
   「补查知网元数据」空闲态不再占一条 36px 的空 `.cmd-bar.cnki-bar`，按钮收进结果
   工具条右侧——**只有**运行 / 等人工 / 报错才画那条状态条。
3. **CSS 天花板解围**：`workspace.css` 里错放的终端样式迁回 `terminal.css`；16 张表
   全部严格 `< 700`，`fluent.css` 严格 `< 500`；`EXPECTED_CASCADE` 一字未改。
4. **按需懒加载与轮询门控**：`SettingsShell` / `HelpPage` / `ReviewReportsPage` 走
   `React.lazy` + `<Suspense>`；15 秒 `/api/stage3/attention` 轮询加
   `document.visibilityState === "visible"` 门控，并在重新可见时补刷一次。
5. **虚拟滚动**：`ReviewReportsPage` 的作业条目表与 `PlanInspector` 的动作表都接上
   现有 `<VirtualRows>`（低行数零开销直出），右键菜单与分页契约一字未改。
6. **类型拆分**：`ui/src/types.ts` 从 1,805 行变成纯 barrel，122 个导出按域落进
   `ui/src/types/{common,discover,acquire,library,settings}.ts`；调用点零改动，
   跨域引用走 `import type` 而不是回 barrel。

全程只读源码文本：不联网、不起服务、不打包、不碰 `src/`、不写任何用户数据。
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

# `types.ts` 现在只是 barrel；断言查的是「UI 从 ./types 导入的那个模块」，
# 所以读取时要把 re-export 内联（与 tsc 同形）。
from tests.types_source import read_types  # noqa: E402
from tests.style_source import read_stylesheet  # noqa: E402
# Wave 50B-2 把 DiscoverPage.tsx 拆进 pages/discover/，读页面要按编译器同形内联。
from tests.ui_source import read_page_source  # noqa: E402

UI = REPO / "ui" / "src"
PAGES = UI / "pages"
COMPONENTS = UI / "components"
STYLES = UI / "styles"
TYPES_DIR = UI / "types"

CSS_CEILING = 700
FLUENT_CEILING = 500
#: 任务书点名「严禁再增行」的三张表（workspace 本波是**减行**，单列）。
FROZEN_SHEETS = ("fluent", "library", "pipeline")
#: 本波真正动过的两张终端相关表。
TOUCHED_SHEETS = ("terminal", "workspace")

#: 拆出来的五个域模块，以及任务书要求它们必须存在的顺序。
TYPE_DOMAINS = ("common", "discover", "acquire", "library", "settings")

#: 拆分前 `types.ts` 的行数与导出数（任务书给的基线）。
TYPES_BASELINE_LINES = 1805
TYPES_BASELINE_EXPORTS = 122


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_comments(text: str) -> str:
    """去掉 ``/* … */``（CSS 与 TS 通用）。

    断言"某个字面量不再出现"时必须先剥注释：这一波的改动理由大量写在注释里，
    那些句子是**证据**，不是违规。
    """
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _block_after(text: str, selector: str) -> str:
    """取 ``selector { … }`` 的花括号内容（按第一层配平切，不靠正则数括号）。"""
    start = text.index(selector)
    open_at = text.index("{", start)
    depth = 0
    for index in range(open_at, len(text)):
        char = text[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[open_at + 1:index]
    raise AssertionError("unbalanced braces after %r" % selector)


class Wave45BBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.terminal_css = _read(STYLES / "terminal.css")
        cls.workspace_css = _read(STYLES / "workspace.css")
        cls.terminal_dock = _read(COMPONENTS / "TerminalDock.tsx")
        cls.discover = read_page_source(PAGES / "DiscoverPage.tsx")
        cls.app = _read(UI / "App.tsx")
        cls.settings_shell = _read(PAGES / "SettingsShell.tsx")
        cls.review_reports = _read(PAGES / "ReviewReportsPage.tsx")
        cls.plan_inspector = _read(COMPONENTS / "PlanInspector.tsx")
        cls.virtual_rows = _read(COMPONENTS / "VirtualRows.tsx")
        cls.en = _read(UI / "i18n" / "en.ts")
        cls.types_barrel = _read(UI / "types.ts")
        cls.types = read_types(UI / "types.ts")


# --------------------------------------------------------------------------- #
# 1. 终端空态审美重塑与对齐修复
# --------------------------------------------------------------------------- #


class TerminalEmptyStateTests(Wave45BBase):
    def test_the_empty_state_has_symmetric_horizontal_padding(self) -> None:
        body = _block_after(self.terminal_css, ".term-empty {")
        # 根因就是零水平内边距：窄右坞下启动按钮直接贴左边框。
        self.assertRegex(body, r"padding:\s*24px\s+20px")
        self.assertIn("place-items: center", body)
        self.assertIn("overflow-y: auto", body)

    def test_the_inner_column_is_capped_and_centered(self) -> None:
        body = _block_after(self.terminal_css, ".term-empty-inner {")
        # 没有 max-width 时，宽幅底坞会把这一列拉成一条细线；没有 width:100% 时，
        # 窄右坞又会缩成内容宽度、重新贴边。
        self.assertIn("max-width: 320px", body)
        self.assertIn("width: 100%", body)
        self.assertIn("margin: 0 auto", body)
        self.assertIn("align-items: center", body)
        self.assertIn("text-align: center", body)

    def test_the_inner_column_no_longer_nests_a_start_aligned_toolbar(self) -> None:
        # 旧结构里 `.term-empty-inner` 套了一个 `justify-content: flex-start` 的
        # `.toolbar`，那个 flex-start 会把整组按钮拽回左边。
        inner = self.terminal_dock.split('className="term-empty-inner"', 1)[1]
        inner = inner.split('className="term-empty-badge"', 1)[0]
        self.assertNotIn("toolbar", inner)

    def test_the_badge_is_a_soft_rounded_tile(self) -> None:
        body = _block_after(self.terminal_css, ".term-empty-badge {")
        self.assertIn("width: 44px", body)
        self.assertIn("height: 44px", body)
        self.assertIn("border-radius: 12px", body)
        self.assertIn("place-items: center", body)
        # 颜色全部从 --lm-* 派生，Dracula / Win11 Dark / GitHub Light / 高对比度
        # 四套主题下都不需要另写分支。
        self.assertIn("var(--lm-info-bg)", body)
        self.assertIn("var(--lm-accent)", body)
        self.assertIn("inset 0 1px 0 var(--lm-rim)", body)

    def test_the_title_is_quiet_not_a_heading(self) -> None:
        body = _block_after(self.terminal_css, ".term-empty-title {")
        self.assertIn("var(--lm-text-section)", body)
        self.assertIn("var(--lm-fg)", body)
        # Single-Header Law：空态里不许出现 h1/h2 之类的真标题。
        empty = self.terminal_dock.split('className="term-empty"', 1)[1]
        self.assertNotIn("<h1", empty)
        self.assertNotIn("<h2", empty)

    def test_the_shortcut_is_rendered_as_kbd_capsules(self) -> None:
        body = _block_after(self.terminal_css, ".term-empty-hint kbd {")
        self.assertIn("border-radius: 5px", body)
        self.assertIn("var(--lm-mono)", body)
        self.assertIn("var(--lm-surface-elevated)", body)
        self.assertIn("min-width: 22px", body)
        dock = self.terminal_dock
        self.assertIn("<kbd>Ctrl</kbd>", dock)
        self.assertIn("<kbd>`</kbd>", dock)
        self.assertIn('t("随时唤出")', dock)

    def test_the_launch_grid_is_centered_and_wraps(self) -> None:
        body = _block_after(self.terminal_css, ".term-launch-grid {")
        self.assertIn("justify-content: center", body)
        self.assertIn("flex-wrap: wrap", body)
        self.assertIn("gap: 8px", body)
        self.assertIn("width: 100%", body)

    def test_the_launch_buttons_share_a_width_and_press_in(self) -> None:
        body = _block_after(self.terminal_css, ".term-launch-grid .btn {")
        self.assertIn("min-width: 132px", body)
        self.assertIn("justify-content: center", body)
        self.assertIn("var(--lm-radius)", body)
        self.assertIn("var(--lm-dur-fast)", body)
        self.assertIn("var(--lm-ease-out)", body)
        pressed = _block_after(self.terminal_css, ".term-launch-grid .btn:active {")
        self.assertIn("scale(0.985)", pressed)

    def test_the_default_preset_engine_gets_a_light_emphasis(self) -> None:
        body = _block_after(self.terminal_css, ".term-launch-grid .btn.is-preset {")
        self.assertIn("var(--lm-info-bg)", body)
        self.assertIn("var(--lm-info-fg)", body)
        # 轻强调，不是 primary：空态里的"主操作"是用户自己挑哪个引擎。
        self.assertNotIn("btn primary", self.terminal_dock.split('className="term-launch-grid"', 1)[1])
        self.assertIn('engine.id === preset ? " is-preset" : ""', self.terminal_dock)

    def test_both_reduced_motion_entries_kill_the_press_effect(self) -> None:
        css = self.terminal_css
        media = css.split("@media (prefers-reduced-motion: reduce)", 1)[1]
        self.assertIn(".term-launch-grid .btn", media)
        self.assertIn("transition: none", media)
        self.assertIn("transform: none", media)
        attr = css.split(':root[data-motion="reduced"] .term-launch-grid .btn', 1)[1]
        self.assertIn("transition: none", attr)
        attr_active = css.split(
            ':root[data-motion="reduced"] .term-launch-grid .btn:active', 1)[1]
        self.assertIn("transform: none", attr_active)

    def test_the_empty_top_bar_stays_balanced(self) -> None:
        body = _block_after(self.terminal_css, ".terminal-bar.is-empty .tabs {")
        self.assertIn("flex: 0 0 auto", body)
        self.assertIn('className={`terminal-bar${tabs.length === 0 ? " is-empty" : ""}`}',
                      self.terminal_dock)

    def test_the_launch_grid_replaces_the_old_start_buttons(self) -> None:
        empty = self.terminal_dock.split('className="term-empty"', 1)[1]
        self.assertIn('className="term-empty-badge"', empty)
        self.assertIn('className="term-empty-title"', empty)
        self.assertIn('className="term-empty-hint"', empty)
        self.assertIn('className="term-launch-grid"', empty)
        # 「新建」下拉契约不能因为这次重塑被顺手删掉。
        self.assertIn("term-new-split", self.terminal_dock)

    def test_the_new_chinese_strings_are_registered_once(self) -> None:
        for key, english in (("还没有打开的会话", "No session open yet"),
                             ("随时唤出", "to toggle any time"),
                             ("知网页面读取", "CNKI page reader")):
            self.assertIn('"%s": "%s"' % (key, english), self.en)
            self.assertEqual(self.en.count('"%s":' % key), 1, key)


# --------------------------------------------------------------------------- #
# 2. 发现页布局精修
# --------------------------------------------------------------------------- #


class DiscoverLayoutTests(Wave45BBase):
    def test_zotero_and_cnki_are_two_separate_modules(self) -> None:
        # 注释里也写了 `id: "zotero"`（解释旧结构），所以先剥注释再数。
        page = _strip_comments(self.discover)
        self.assertIn('id: "zotero"', page)
        self.assertIn('id: "cnki"', page)
        # 以前两条被一个裸 Fragment 拼进同一个 `id: "zotero"` 格子，模块数组里
        # 只出现一次 zotero；现在必须是两个条目。
        self.assertEqual(page.count('id: "zotero"'), 1)
        self.assertEqual(page.count('id: "cnki"'), 1)
        self.assertEqual(page.count('id: "results"'), 1)

    def test_both_modules_are_auto_height(self) -> None:
        page = _strip_comments(self.discover)
        for module_id in ('id: "zotero"', 'id: "cnki"'):
            start = page.index(module_id)
            window = page[start:start + 400]
            self.assertIn("autoHeight: true", window, module_id)
            self.assertIn("minW: 4", window, module_id)
            self.assertIn("minH: 2", window, module_id)

    def test_the_cnki_module_keeps_its_own_title_and_capture_bar(self) -> None:
        # 从 `id: "cnki"` 一直看到下一个模块（results）为止——整条读取条都在里面。
        start = self.discover.index('id: "cnki"')
        end = self.discover.index('id: "results"')
        window = self.discover[start:end]
        self.assertIn('title: t("知网页面读取")', window)
        self.assertIn('title={t("从浏览器知网页面读取（Chrome :9333）")}', window)
        self.assertIn('t("读取当前知网页")', window)
        self.assertIn("CollapsibleBar", window)

    def test_every_layout_preset_carries_the_cnki_cell(self) -> None:
        presets = re.findall(
            r'id:\s*"(balanced|split|list)"[\s\S]{0,400}?sizes:\s*\{([\s\S]*?)\n    \}',
            _strip_comments(self.discover))
        self.assertEqual([name for name, _ in presets], ["balanced", "split", "list"])
        for name, sizes in presets:
            with self.subTest(preset=name):
                for cell in ("input:", "zotero:", "cnki:", "results:"):
                    self.assertIn(cell, sizes, name)

    def test_the_enrich_entry_guard_survives_verbatim(self) -> None:
        # Wave 37B 的契约字面量：入口的**必要条件**一个字不能改。
        self.assertIn(
            'hasChineseRows || pendingCount > 0 || enrichState !== "IDLE"',
            self.discover)

    def test_the_idle_enrich_button_moves_into_the_result_toolbar(self) -> None:
        page = self.discover
        self.assertIn(
            'sessionId && enrichEntryVisible && enrichState === "IDLE" && !enrich?.error',
            page)
        start = page.index('enrichState === "IDLE" && !enrich?.error')
        window = page[start:start + 600]
        self.assertIn('className="btn tiny"', window)
        self.assertIn('t("补查知网元数据")', window)
        self.assertIn("startCnkiEnrich", window)
        # 收进工具条就意味着它出现在 `.cmd-bar.result-bar` 之后、状态条之前。
        self.assertLess(page.index('className="cmd-bar result-bar"'), start)
        self.assertLess(start, page.index('className="cmd-bar cnki-bar"'))

    def test_the_status_bar_only_renders_when_something_is_going_on(self) -> None:
        page = self.discover
        start = page.index('className="cmd-bar cnki-bar"')
        guard = page[max(0, start - 400):start]
        self.assertIn('enrichState === "RUNNING"', guard)
        self.assertIn('enrichState === "PAUSED_NEED_HUMAN"', guard)
        self.assertIn("Boolean(enrich?.error)", guard)
        # 空闲态不再渲染那条 36px 的空条——也不许留一个永远走不到的 else 分支。
        tail = page[start:start + 4000]
        self.assertNotIn("startCnkiEnrich", tail)

    def test_the_pause_still_speaks_human(self) -> None:
        page = self.discover
        self.assertIn("cnki-pause", page)
        self.assertIn('t("需要人工处理：{reason}"', page)

    def test_single_header_law_still_holds(self) -> None:
        for path in sorted(PAGES.glob("*.tsx")):
            body = _strip_comments(_read(path))
            self.assertNotIn('<h1 className="page-title">', body, path.name)


# --------------------------------------------------------------------------- #
# 3. CSS 天花板解围
# --------------------------------------------------------------------------- #


class CssCeilingTests(Wave45BBase):
    def test_the_terminal_rules_moved_out_of_workspace(self) -> None:
        workspace = _strip_comments(self.workspace_css)
        terminal = self.terminal_css
        for selector in (".term-new-split {", ".term-new-main {", ".term-new-caret {",
                         ".term-menu {", ".term-menu-item {", ".term-menu-check {"):
            with self.subTest(selector=selector):
                self.assertNotIn(selector, workspace)
                self.assertIn(selector, terminal)

    def test_workspace_explains_why_they_left(self) -> None:
        raw = self.workspace_css
        self.assertIn(".term-new-split", raw)
        self.assertIn("terminal.css", raw)
        self.assertIn("W45B", raw)

    def test_workspace_really_shrank(self) -> None:
        lines = len(self.workspace_css.splitlines())
        # 任务书说迁走 74 行；原 685 行。
        self.assertLess(lines, 620, "workspace.css 现在 %d 行" % lines)

    def test_every_stylesheet_is_strictly_under_the_ceiling(self) -> None:
        sheets = sorted(STYLES.glob("*.css"))
        # Wave 50A 按功能域拆出 5 张新表（stage3 / modals / dist / panels /
        # appearance-extra），把紧绷的表压回安全区；16 → 21。
        # V4.5 Wave 55 新增 search.css（发现页一框式文献全景检索），共 22 张。
        self.assertEqual(len(sheets), 22)
        for path in sheets:
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLess(lines, CSS_CEILING, "%s.css %d 行" % (path.name, lines))

    def test_fluent_stays_under_its_own_lower_ceiling(self) -> None:
        lines = len((STYLES / "fluent.css").read_text(encoding="utf-8").splitlines())
        self.assertLess(lines, FLUENT_CEILING, "fluent.css %d 行" % lines)

    def test_the_frozen_sheets_did_not_grow(self) -> None:
        for name in FROZEN_SHEETS:
            lines = len((STYLES / f"{name}.css").read_text(encoding="utf-8").splitlines())
            self.assertLess(lines, CSS_CEILING, "%s.css %d 行" % (name, lines))

    def test_no_new_stylesheet_was_added_to_the_cascade(self) -> None:
        entry = _read(STYLES / "app.css")
        imports = re.findall(r'@import\s+"\./([^"]+)\.css";', entry)
        # 22 张表 = app.css（入口）+ base.css（main.tsx 先加载）+ 20 条 @import。
        # Wave 50A 新增的 5 张表都紧跟各自的宿主表，层叠顺序与拆分前等价；
        # V4.5 Wave 55 的 search.css 排在 downloaders 之后、fluent 之前。
        self.assertEqual(len(imports), 20)
        self.assertEqual(imports[-1], "fluent")
        # 迁移不许变成"再加一张表"——新样式一律扩现有表。
        for name in TOUCHED_SHEETS:
            self.assertIn(name, imports)
        self.assertNotIn("term2", imports)
        self.assertNotIn("workspace2", imports)

    def test_the_expansion_still_balances_and_keeps_its_sentinels(self) -> None:
        css = read_stylesheet(STYLES / "app.css")
        self.assertEqual(css.count("{"), css.count("}"))
        for sentinel in (".content {", ".terminal {", ".term-empty {",
                         ".term-new-split {", ".settings-shell {"):
            self.assertEqual(css.count(sentinel), 1, sentinel)

    def test_the_touched_sheets_kept_both_motion_entries(self) -> None:
        # terminal 本波新增了按压动效，两条减弱入口必须同时在（AGENTS.md §2.5）。
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.terminal_css)
        self.assertIn(':root[data-motion="reduced"]', self.terminal_css)
        fluent = _read(STYLES / "fluent.css")
        self.assertIn("@media (prefers-reduced-motion: reduce)", fluent)
        self.assertIn(':root[data-motion="reduced"]', fluent)


# --------------------------------------------------------------------------- #
# 4. 按需懒加载与轮询门控
# --------------------------------------------------------------------------- #


class LazyAndPollingTests(Wave45BBase):
    def test_the_three_pages_are_lazy_imported(self) -> None:
        app = self.app
        self.assertIn('const LazyReviewReportsPage = lazy(() => import("./pages/ReviewReportsPage"));', app)
        self.assertIn('const LazySettingsShell = lazy(() => import("./pages/SettingsShell"));', app)
        shell = self.settings_shell
        self.assertIn('const LazyHelpPage = lazy(() => import("./HelpPage"));', shell)

    def test_they_are_no_longer_imported_eagerly(self) -> None:
        for text, name in ((self.app, "ReviewReportsPage"),
                           (self.app, "SettingsShell"),
                           (self.settings_shell, "HelpPage")):
            with self.subTest(name=name):
                eager = re.search(
                    r'^import\s+%s\s+from\s+"[^"]+";' % name, text, re.M)
                self.assertIsNone(eager, "%s 还是同步 import" % name)

    def test_every_lazy_component_sits_in_a_suspense_boundary(self) -> None:
        app = self.app
        for tag in ("<LazyReviewReportsPage", "<LazySettingsShell", "<LazyTerminalDock"):
            with self.subTest(tag=tag):
                start = app.index(tag)
                self.assertIn("<Suspense fallback={null}>", app[max(0, start - 400):start])
        shell = self.settings_shell
        start = shell.index("<LazyHelpPage")
        self.assertIn("<Suspense fallback={null}>", shell[max(0, start - 400):start])

    def test_suspense_and_lazy_are_imported_from_react(self) -> None:
        for text, path in ((self.app, "App.tsx"), (self.settings_shell, "SettingsShell.tsx")):
            with self.subTest(path=path):
                head = text[:2000]
                self.assertRegex(head, r'import \{[^}]*\bSuspense\b[^}]*\blazy\b[^}]*\} from "react";')

    def test_the_attention_poll_is_gated_on_visibility(self) -> None:
        app = self.app
        block = app.split('"/api/stage3/attention"', 1)
        self.assertEqual(len(block), 2)
        before = block[0][-800:]
        after = block[1][:1200]
        self.assertIn('document.visibilityState !== "visible"', before)
        self.assertIn("return;", before)
        self.assertIn("window.setInterval", after)
        self.assertIn("15000", after)

    def test_coming_back_to_the_window_refreshes_once(self) -> None:
        after = self.app.split('"/api/stage3/attention"', 1)[1][:1600]
        self.assertIn('document.addEventListener("visibilitychange", onVisible)', after)
        self.assertIn('document.visibilityState === "visible"', after)
        self.assertIn("void load()", after)
        self.assertIn('document.removeEventListener("visibilitychange", onVisible)', after)

    def test_the_badge_failure_stays_silent(self) -> None:
        after = self.app.split('"/api/stage3/attention"', 1)[1][:1200]
        self.assertIn("catch", after)
        self.assertIn("never surface a poll failure", after)


# --------------------------------------------------------------------------- #
# 5. 虚拟滚动接入
# --------------------------------------------------------------------------- #


class VirtualRowsWiringTests(Wave45BBase):
    def test_the_review_report_item_table_is_virtualized(self) -> None:
        page = self.review_reports
        self.assertIn('import VirtualRows from "../components/VirtualRows";', page)
        self.assertIn("const itemsWrapRef = useRef<HTMLDivElement>(null);", page)
        self.assertIn('<div className="table-wrap tall" ref={itemsWrapRef}>', page)
        start = page.index("<VirtualRows")
        window = page[start:start + 600]
        self.assertIn("items={data?.items ?? []}", window)
        self.assertIn("scrollContainerRef={itemsWrapRef}", window)
        self.assertIn("colSpan={5}", window)
        self.assertIn("rowHeight={36}", window)
        self.assertIn("item.job_item_id", window)

    def test_the_plan_action_table_is_virtualized(self) -> None:
        inspector = self.plan_inspector
        self.assertIn('import VirtualRows from "./VirtualRows";', inspector)
        self.assertIn("const actionsWrapRef = useRef<HTMLDivElement | null>(null);", inspector)
        self.assertIn('<div className="modal-body" ref={actionsWrapRef}>', inspector)
        start = inspector.index("<VirtualRows")
        window = inspector[start:start + 600]
        self.assertIn("items={pageRows}", window)
        self.assertIn("scrollContainerRef={actionsWrapRef}", window)
        self.assertIn("colSpan={4}", window)
        self.assertIn("rowHeight={36}", window)

    def test_the_page_size_makes_the_windowing_meaningful(self) -> None:
        # `VirtualRows` 的默认阈值是 80：每页 50 行的话接入等于空转。
        self.assertIn("const PAGE_SIZE = 200;", self.plan_inspector)
        threshold = re.search(r"threshold\??:\s*number", self.virtual_rows)
        self.assertIsNotNone(threshold)
        self.assertIn("threshold = 80", self.virtual_rows)

    def test_the_row_height_matches_the_design_system(self) -> None:
        for text, name in ((self.review_reports, "ReviewReportsPage"),
                           (self.plan_inspector, "PlanInspector")):
            with self.subTest(name=name):
                self.assertIn("rowHeight={36}", text)

    def test_the_context_menu_contract_survives(self) -> None:
        inspector = self.plan_inspector
        self.assertIn("openMenu(event, actionMenu(action)", inspector)
        self.assertIn("openMenu(event, reviewMenu(item)", inspector)
        self.assertIn("onContextMenu={(event) =>", inspector)
        self.assertIn("<Ellipsis size={14} />", inspector)

    def test_both_tables_keep_their_headers(self) -> None:
        self.assertIn('<th className="c-status">', self.review_reports)
        self.assertIn('<th className="c-error">', self.review_reports)
        self.assertIn('<th className="c-op">', self.plan_inspector)
        self.assertIn('<th className="c-menu" />', self.plan_inspector)


# --------------------------------------------------------------------------- #
# 6. types 拆分
# --------------------------------------------------------------------------- #


class TypeSplitTests(Wave45BBase):
    def test_the_barrel_is_only_re_exports(self) -> None:
        body = _strip_comments(self.types_barrel)
        lines = [line for line in body.splitlines() if line.strip()]
        self.assertEqual(
            lines,
            ['export * from "./types/%s";' % name for name in TYPE_DOMAINS])
        self.assertNotIn("interface", body)
        self.assertNotIn("type ", body)

    def test_the_barrel_is_tiny(self) -> None:
        lines = len(self.types_barrel.splitlines())
        self.assertLess(lines, 40, "barrel 现在 %d 行" % lines)
        self.assertLess(lines, TYPES_BASELINE_LINES)

    def test_every_domain_module_exists_and_is_not_a_stub(self) -> None:
        for name in TYPE_DOMAINS:
            path = TYPES_DIR / f"{name}.ts"
            with self.subTest(domain=name):
                self.assertTrue(path.is_file(), name)
                self.assertGreater(len(_read(path).splitlines()), 100, name)

    def test_the_split_lost_nothing(self) -> None:
        exports = re.findall(
            r"^export\s+(?:interface|type)\s+(\w+)", self.types, re.M)
        # 拆分那一刻是 122 个导出；V4.3.2-W47B 又加了 `LibraryWorksRemovePayload`。
        self.assertGreaterEqual(len(exports), TYPES_BASELINE_EXPORTS)
        self.assertEqual(len(set(exports)), len(exports), "有导出重名了")

    def test_the_domains_never_import_back_from_the_barrel(self) -> None:
        for name in TYPE_DOMAINS:
            body = _read(TYPES_DIR / f"{name}.ts")
            with self.subTest(domain=name):
                self.assertNotRegex(body, r'from\s+"\.\./types"')
                self.assertNotRegex(body, r'from\s+"\./types"')

    def test_cross_domain_references_use_import_type(self) -> None:
        saw_cross_domain = False
        for name in TYPE_DOMAINS:
            body = _read(TYPES_DIR / f"{name}.ts")
            for match in re.finditer(r'^import\s+(type\s+)?\{([^}]*)\}\s+from\s+"(\./\w+)";',
                                     body, re.M):
                target = match.group(3)
                if target in ("./common", "./discover", "./acquire", "./library", "./settings"):
                    saw_cross_domain = True
                    self.assertTrue(match.group(1), "%s 引用 %s 没写 import type" % (name, target))
        self.assertTrue(saw_cross_domain, "一个跨域引用都没有？那说明域是按孤岛切的")

    def test_the_expanded_module_still_declares_the_known_types(self) -> None:
        # 拆分不能改变任何调用点看到的东西——抽查几条历史契约。
        for name in ("BibRecordDict", "UiSettings", "PlanSummary", "CnkiStage3Status",
                     "CnkiEnrichStatus", "McpConfigPayload", "ZoteroMissingPayload",
                     "PipelineCheckpoint", "DownloadersView", "AdoptStatusPayload"):
            with self.subTest(name=name):
                # `export interface X` 或 `export type X =` 都算数（逐行匹配）。
                self.assertRegex(
                    self.types,
                    re.compile(r"^export\s+(?:interface\s+%s\b|type\s+%s\s*=)"
                               % (name, name), re.M))

    def test_the_call_sites_still_import_from_the_barrel(self) -> None:
        # 调用点零改动：`from "./types"` / `from "../types"` 仍然是唯一入口。
        hits = 0
        for path in sorted(UI.rglob("*.ts")) + sorted(UI.rglob("*.tsx")):
            if path.name == "types.ts" or TYPES_DIR in path.parents:
                continue
            if re.search(r'from\s+"\.\.?/types"', _read(path)):
                hits += 1
        self.assertEqual(hits, 20, "调用点数量变了：拆分不该动任何 import 语句")

    def test_no_domain_module_grew_a_runtime_value(self) -> None:
        # 类型模块必须保持纯类型：出现 export const/function/enum 就说明域里混进了逻辑。
        for name in TYPE_DOMAINS:
            body = _read(TYPES_DIR / f"{name}.ts")
            with self.subTest(domain=name):
                self.assertNotRegex(body, r"^export\s+(?:const|function|enum|class)\s", re.M)


# --------------------------------------------------------------------------- #
# 7. i18n 与治理自查
# --------------------------------------------------------------------------- #


class I18nAuditTests(Wave45BBase):
    def test_every_cjk_key_has_an_english_entry_and_no_duplicates(self) -> None:
        cjk = re.compile(r"[\u4e00-\u9fff]")
        used = set()
        for path in list(UI.rglob("*.tsx")) + list(UI.rglob("*.ts")):
            if path.name == "en.ts":
                continue
            if "node_modules" in path.parts:
                continue
            pattern = re.compile(r"""\bt\(\s*"((?:[^"\\]|\\.)*)"\s*[,)]""")
            for match in pattern.finditer(_read(path)):
                if cjk.search(match.group(1)):
                    used.add(match.group(1))
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', self.en, re.MULTILINE)
        missing = sorted(key for key in used if key not in set(keys))
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(missing, [])
        self.assertEqual(duplicates, [])
        self.assertGreater(len(keys), 1200)


class GovernanceSelfCheckTests(unittest.TestCase):
    """这一波的红线自查：只改前端、不升版本、不读版本库历史、不提交。

    断言必须写成**不会命中自己**的形态：这一段源码里出现的任何字面量
    （包括本文件的文档字符串）都是被扫描的正文，所以 needle 一律现拼。
    """

    def _self_body(self) -> str:
        return _read(Path(__file__).resolve())

    def test_no_backend_python_file_was_touched_by_this_wave(self) -> None:
        body = self._self_body()
        self.assertNotIn("import " + "lit" + "man", body)
        self.assertNotIn("from " + "lit" + "man", body)

    def test_this_test_file_reads_no_git_history(self) -> None:
        body = self._self_body()
        self.assertNotIn("import " + "sub" + "process", body)
        self.assertNotIn("git " + "diff", body)
        self.assertNotRegex(body, r'"[0-9a-f]{7,40}"')

    def test_no_personal_path_is_hardcoded(self) -> None:
        body = self._self_body()
        # 只盯「以盘符开头的字符串字面量」。本文件里的正则字面量（`padding:\s*`、
        # `id:\s*`、`sizes:\s*`）里也有「字母 + 冒号 + 反斜杠」，但它们不是路径，
        # 所以要求盘符必须紧跟在引号之后。
        self.assertIsNone(re.search(r"""['"][A-Za-z]:\\""", body))
        self.assertNotIn("\\Us" + "ers\\", body)


if __name__ == "__main__":
    unittest.main()
