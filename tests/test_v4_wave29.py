"""V4.1 Wave 29 — 自然高度、Stage-3 单一主 CTA、出版商溢出、排版阶梯与表格工艺。

Wave 29 修的四件事全部来自真实截图，不是审美偏好：

1. **ModuleGrid 的死空白**：收起态的 `CollapsibleBar`（约 40px）被
   `grid-row: span 2` 钉在 240px 的轨道里，下面留着约 200px 空白；Acquisition
   页空闲态的 Stage-2 卡同理，在 Stage-3 上方顶出一个大空盒。
2. **两个主按钮并排**：Stage-3 里「一键校园网补齐」与「批量校验归档」都是
   `.btn.primary`，等于告诉用户"这两个一样重要"，于是两个都不重要。
3. **出版商药丸汤**：12 个出版商平铺成一排 `.chip`，把动作行挤成两行，而其中
   8 个用户一个季度也点不到一次。
4. **标题压不过 DOI**：表格所有单元格同一个字号，等宽的 DOI 与中文标题一样重，
   眼睛每次都要先解析一遍哪些是 ID 才能找到标题。

这一份测试守的是**这些修复不会被下一波改回去**。全程只读文件，不联网、
不启服务、不碰用户目录、不写任何用户数据。
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)
from tests.ui_source import read_page_source  # noqa: E402

UI = REPO / "ui" / "src"
STYLES = UI / "styles"
COMPONENTS = UI / "components"
PAGES = UI / "pages"

from tests.style_source import read_stylesheet  # noqa: E402

VERSION = "4.3.2"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_css_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _strip_jsx_comments(text: str) -> str:
    """剥掉 ``{/* … */}`` 与 ``/* … */``。

    断言"某个文案不该再出现"时必须先剥注释：改动点在注释里被解释过，
    那句话是**证据**，不是违规。
    """
    return re.sub(r"\{?/\*.*?\*/\}?", "", text, flags=re.S)


def _rule(css: str, selector: str) -> str:
    """取出一条规则的声明体（不含选择器与花括号）。

    不走正则，直接按花括号配平扫描。理由：正则版在两处会咬人——
    查 ``.pub-n`` 会先撞上 ``.pub-tab.is-low .pub-n``（断言变成了"另一个规则
    碰巧含有这个词"）；分组选择器 ``.table td.c-title,`` 后面跟的是逗号而不是
    花括号，简单拼 ``selector\\s*\\{`` 直接找不到规则。

    这里按"选择器列表里的**完整一项**"精确匹配，所以分组与后代都不会误命中。
    """
    index = 0
    length = len(css)
    while index < length:
        brace = css.find("{", index)
        if brace < 0:
            break
        head = css[index:brace]
        index = brace + 1
        depth = 1
        while index < length and depth:
            if css[index] == "{":
                depth += 1
            elif css[index] == "}":
                depth -= 1
            index += 1
        if depth:
            break
        body = css[brace + 1:index - 1]
        # 选择器列表里的每一项单独比对，避免 `.pub-n` 命中 `.pub-tab.is-low .pub-n`。
        if any(part.strip() == selector for part in head.split(",")):
            return body
    raise AssertionError("样式表里找不到规则 %s" % selector)


# --------------------------------------------------------------------------- #
# 1. ModuleGrid 自然高度：autoHeight 不许跨行
# --------------------------------------------------------------------------- #


class ModuleGridAutoHeightTests(unittest.TestCase):
    """根因：`grid-row: span N` 把 40px 的收起条钉在 240px 的轨道里。"""

    def setUp(self):
        self.grid = _read(COMPONENTS / "ModuleGrid.tsx")
        self.workspace = _strip_css_comments(_read(STYLES / "workspace.css"))

    def test_an_auto_height_cell_does_not_span_rows(self):
        self.assertIn('gridRow: autoHeight ? "auto" : `span ${span.h}`', self.grid,
                      "自适应高度的单元必须写 grid-row: auto，而不是继续跨行")
        # 普通单元的跨行行为不能被顺手改掉：编辑态仍然要看得见"我占了几行"。
        self.assertIn("`span ${span.h}`", self.grid)

    def test_the_auto_height_cell_does_not_stretch_or_keep_a_floor(self):
        body = _rule(self.workspace, ".grid-cell.is-auto-height")
        self.assertIn("height: auto", body)
        self.assertIn("min-height: 0", body,
                      "min-height: 112px 会让 36px 的收起条仍然占 112px")
        self.assertIn("align-self: start", body,
                      "不加 align-self: start，stretch 会把单元拉满整条轨道")
        self.assertIn("grid-row: auto", body)

    def test_the_row_track_shrinks_to_content_when_an_auto_cell_exists(self):
        self.assertIn(".grid-body:has(> .grid-cell.is-auto-height)", self.workspace)
        body = _rule(self.workspace, ".grid-body:has(> .grid-cell.is-auto-height)")
        self.assertIn("grid-auto-rows: auto", body,
                      "轨道下限 112px 会让 36px 的收起条仍然占 112px")

    def test_the_fixed_height_cell_is_untouched(self):
        body = _rule(self.workspace, ".grid-cell")
        self.assertIn("height: calc(var(--row-span, 1) * 112px", body,
                      "普通卡片必须仍然精确等于它占的行高：内部滚动条的位置才可预测")

    def test_the_three_collapsible_modules_declare_auto_height(self):
        for page, module in (("DiscoverPage.tsx", "input"),
                             ("DiscoverPage.tsx", "zotero"),
                             ("AcquirePage.tsx", "stage2")):
            body = read_page_source(PAGES / page)
            with self.subTest(page=page, module=module):
                # 模块声明块：id 之后到 node 之前必须出现 autoHeight: true。
                block = re.search(
                    r'id:\s*"%s"(.*?)node:' % re.escape(module), body, flags=re.S)
                self.assertIsNotNone(block, "%s 里找不到模块 %s" % (page, module))
                self.assertIn("autoHeight: true", block.group(1),
                              "%s 的 %s 模块必须自适应高度，否则会留死空白" % (page, module))

    def test_the_acquire_stage2_preset_is_compact_by_default(self):
        body = read_page_source(PAGES / "AcquirePage.tsx")
        presets = re.search(r"const PRESETS: GridPreset\[\] = \[(.*?)\n\];", body, flags=re.S)
        self.assertIsNotNone(presets, "AcquirePage 的 PRESETS 不见了")
        inner = presets.group(1)
        # 注意：这里的断言正则**自己**不能长成"盘符 + 反斜杠"的形状——本文件
        # 也在被卫生检查扫（见 HygieneTests），一个紧跟冒号的反斜杠会被
        # DRIVE_ROOT 误伤。写成拼接形式，把反斜杠挪到冒号前面就避开了。
        for match in re.finditer(r"stage2:\s*\{[^}]*\}", inner):
            self.assertRegex(match.group(0), r"h" + r"\s*:\s*1\b",
                             "Stage-2 是自适应高度单元，默认 h 必须是 1：%s" % match.group(0))

    def test_the_narrow_layout_safety_net_still_collapses_the_grid(self):
        self.assertIn("@container (max-width: 860px)", self.workspace)


# --------------------------------------------------------------------------- #
# 2. Stage-3：间距、单一主 CTA、出版商溢出
# --------------------------------------------------------------------------- #


class Stage3ActionTests(unittest.TestCase):
    def setUp(self):
        self.acquire = read_page_source(PAGES / "AcquirePage.tsx")
        self.acquire_jsx = _strip_jsx_comments(self.acquire)
        self.pipeline = _strip_css_comments(_read(STYLES / "stage3.css"))

    def test_the_action_row_and_publisher_bar_are_separated(self):
        body = _rule(self.pipeline, ".stage3-actions")
        self.assertIn("margin-bottom: var(--lm-space-3)", body,
                      "动作行与出版商过滤条之间必须有 12px 的缝，不能贴着")
        bar = _rule(self.pipeline, ".publisher-bar")
        self.assertRegex(bar, r"margin:\s*0 0 10px",
                         "过滤条与表格之间要留 10px")

    def test_the_action_row_carries_the_spacing_class(self):
        self.assertIn('className="cmd-bar stage3-actions"', self.acquire_jsx)

    def test_only_one_primary_cta_is_rendered_at_a_time(self):
        """两个实心主按钮并排 = 两个都不重要。主 CTA 跟着 staging 有没有 PDF 走。"""
        self.assertIn('className={`btn${stagingPdfCount === 0 ? " primary" : ""}`}',
                      self.acquire_jsx)
        self.assertIn('className={`btn${stagingPdfCount > 0 ? " primary" : ""}`}',
                      self.acquire_jsx)
        # Stage-3 的动作行里不许再出现写死的 `btn primary`。
        actions = re.search(
            r'className="cmd-bar stage3-actions"(.*?)className="cmd-trigger',
            self.acquire_jsx, flags=re.S)
        self.assertIsNotNone(actions, "找不到 Stage-3 动作行")
        self.assertNotIn('className="btn primary"', actions.group(1),
                         "Stage-3 动作行里又出现了写死的主按钮")

    def test_the_primary_cta_is_driven_by_the_staging_count(self):
        self.assertIn("const stagingPdfCount = stage3?.staging_pdf_count ?? 0;", self.acquire)

    def test_the_publisher_bar_overflows_into_a_popover(self):
        self.assertIn("const PUBLISHER_INLINE = 4;", self.acquire)
        self.assertIn("const inlinePublishers = publisherGroups.slice(0, PUBLISHER_INLINE);",
                      self.acquire)
        self.assertIn("const overflowPublishers = publisherGroups.slice(PUBLISHER_INLINE);",
                      self.acquire)
        self.assertIn('className="publisher-bar"', self.acquire_jsx)
        self.assertIn("pub-tab", self.acquire_jsx)
        self.assertIn('label={t("更多来源")}', self.acquire_jsx)

    def test_the_overflow_trigger_shows_a_dot_when_a_hidden_publisher_is_active(self):
        self.assertIn("const overflowActive = overflowPublishers.some(", self.acquire)
        self.assertIn("active={overflowActive}", self.acquire_jsx,
                      "隐藏的出版商被选中时，触发器上必须有一个指示点")

    def test_the_overflow_items_are_structured_popover_entries(self):
        self.assertIn("items={overflowPublishers.map((group) => ({", self.acquire_jsx)
        self.assertIn("checked: publisherFilter === group.publisher_hint", self.acquire_jsx)

    def test_the_bulky_chip_soup_is_gone(self):
        self.assertNotIn('className="chips publisher-chips"', self.acquire_jsx,
                         "出版商过滤条又退回成一排药丸了")

    def test_the_publisher_tabs_are_compact_and_underline_the_active_one(self):
        tab = _rule(self.pipeline, ".pub-tab")
        self.assertRegex(tab, r"height:\s*26px")
        self.assertIn("border-bottom: 2px solid transparent", tab)
        active = _rule(self.pipeline, ".pub-tab.is-active")
        self.assertIn("border-bottom-color: var(--lm-accent)", active)
        self.assertRegex(active, r"font-weight:\s*600")

    def test_the_publisher_count_is_quiet(self):
        count = _rule(self.pipeline, ".pub-n")
        self.assertIn("var(--lm-ink-4)", count)
        self.assertIn("tabular-nums", count)

# --------------------------------------------------------------------------- #
# 3. 排版阶梯与四级墨色在表格里的落地
# --------------------------------------------------------------------------- #


class TypographyApplicationTests(unittest.TestCase):
    def setUp(self):
        self.base = _strip_css_comments(_read(STYLES / "base.css"))
        self.controls = _strip_css_comments(_read(STYLES / "controls.css"))

    def test_paper_titles_outrank_monospace_dois(self):
        title = _rule(self.controls, ".table td.c-title")
        self.assertIn("var(--lm-text-title)", title)
        self.assertIn("var(--lm-ink-1)", title)
        mono = _rule(self.controls, ".table td.mono")
        self.assertIn("var(--lm-text-mono)", mono)
        self.assertIn("var(--lm-ink-2)", mono)

    def test_the_title_ramp_is_bigger_and_heavier_than_the_mono_ramp(self):
        self.assertRegex(self.base, r"--lm-text-title:\s*13\.5px")
        self.assertRegex(self.base, r"--lm-text-mono:\s*12px")
        self.assertRegex(self.base, r"--lm-text-title-weight:\s*500")
        self.assertRegex(self.base, r"--lm-text-mono-weight:\s*400")

    def test_semantic_tokens_are_reachable_from_the_stylesheets(self):
        """语义色板必须真的被用上，否则它只是 base.css 里的一串死变量。"""
        body = self.controls
        self.assertRegex(body, r"var\(--lm-ink-[1234]\)")
        # Wave 50A 把 pipeline.css 的尾部（Stage-3 / Stage-2 诊断）拆成了 stage3.css：
        # 这两个令牌原先就是在那段里被用上的，所以改查**整条级联**——断言的意图是
        # "令牌真的有人用"，不是"令牌恰好写在某一个文件里"。
        cascade = _strip_css_comments(read_stylesheet(STYLES / "app.css"))
        self.assertIn("var(--lm-space-3)", cascade)
        self.assertIn("var(--lm-text-meta)", cascade)


# --------------------------------------------------------------------------- #
# 4. 表格工艺
# --------------------------------------------------------------------------- #


class TableCraftTests(unittest.TestCase):
    def setUp(self):
        self.controls = _strip_css_comments(_read(STYLES / "controls.css"))

    def test_the_header_is_a_sticky_frosted_bar(self):
        header = _rule(self.controls, ".table thead th")
        for needle in ("position: sticky", "top: 0", "z-index: 2",
                       "backdrop-filter: blur(12px)",
                       "color: var(--lm-ink-3)", "border-bottom: 1px solid var(--lm-border)"):
            self.assertIn(needle, header, "表头缺少「%s」" % needle)
        self.assertRegex(header, r"font-size:\s*11\.5px")
        self.assertRegex(header, r"font-weight:\s*600")
        self.assertIn("var(--lm-bg-card) 88%", header)

    def test_rows_are_36px_with_a_subtle_hover_tint(self):
        self.assertRegex(_rule(self.controls, ".table tbody td"), r"height:\s*36px")
        hover = _rule(self.controls, ".table tbody tr:hover td")
        self.assertRegex(hover, r"var\(--lm-fg\)\s*3%",
                         "悬停染色必须极淡：4% 在深色主题下已经是一条明显的横条")

    def test_selection_is_a_left_accent_bar_not_a_row_fill(self):
        selected = _rule(self.controls, ".table tbody tr.is-selected td")
        self.assertIn("var(--lm-accent)", selected)
        first = _rule(self.controls, ".table tbody tr.is-selected td:first-child")
        self.assertIn("inset 2px 0 0 var(--lm-accent)", first,
                      "Win11 式选中指示是左侧 2px 强调条，不是整行换底色")

    def test_the_horizontal_scrollbar_never_covers_the_last_row(self):
        wrap = _rule(self.controls, ".table-wrap:has(> .table)")
        self.assertRegex(wrap, r"padding-bottom:\s*8px")


# --------------------------------------------------------------------------- #
# 5. EmptyState 与骨架屏
# --------------------------------------------------------------------------- #


class EmptyStateTests(unittest.TestCase):
    def setUp(self):
        self.component = _read(COMPONENTS / "EmptyState.tsx")
        self.controls = _strip_css_comments(_read(STYLES / "controls.css"))

    def test_the_component_is_a_plain_function_with_the_documented_props(self):
        self.assertIn("export default function EmptyState", self.component)
        for prop in ("icon", "title", "hint", "action", "compact"):
            self.assertIn(prop, self.component, "EmptyState 少了 %s 属性" % prop)

    def test_the_component_does_not_invent_copy(self):
        """它只负责形态，不负责造句：文案由调用方过 t() 传入。"""
        self.assertNotIn("useT", self.component,
                         "EmptyState 不该自己取 t()：文案是调用方的事")

    def test_every_page_adopts_it(self):
        for name in ("DiscoverPage", "AcquirePage", "LibraryPage", "ReviewReportsPage"):
            body = read_page_source(PAGES / ("%s.tsx" % name))
            with self.subTest(page=name):
                self.assertIn("import EmptyState", body)
                self.assertIn("<EmptyState", body)

    def test_the_empty_state_is_calm_and_centered(self):
        root = _rule(self.controls, ".empty-state")
        self.assertIn("align-items: center", root)
        self.assertIn("text-align: center", root)
        icon = _rule(self.controls, ".empty-state-icon")
        self.assertIn("border-radius: 999px", icon, "图标要有一枚淡圆光晕")
        title = _rule(self.controls, ".empty-state-title")
        self.assertIn("var(--lm-ink-2)", title)
        self.assertRegex(title, r"font-weight:\s*500")
        hint = _rule(self.controls, ".empty-state-hint")
        self.assertIn("var(--lm-ink-3)", hint)
        self.assertIn("var(--lm-text-meta)", hint)

    def test_the_compact_variant_is_smaller(self):
        compact = _rule(self.controls, ".empty-state.is-compact")
        self.assertRegex(compact, r"padding:\s*14px 12px")
        self.assertIn(".empty-state.is-compact .empty-state-icon", self.controls)

    def test_the_library_loading_state_uses_skeletons(self):
        library = read_page_source(PAGES / "LibraryPage.tsx")
        self.assertIn('className="skeleton-list"', library)
        self.assertIn('className="skeleton-row"', library)
        self.assertIn('className="skeleton-row is-short"', library)
        self.assertIn('aria-busy="true"', library, "骨架屏必须对读屏器声明自己在加载")

    def test_skeletons_freeze_under_both_reduced_motion_entries(self):
        self.assertIn("@keyframes lm-skeleton", self.controls)
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.controls)
        self.assertIn(':root[data-motion="reduced"] .skeleton-row', self.controls)
        # 两条入口下都必须是 animation: none。
        for block in re.findall(
                r"(?:@media \(prefers-reduced-motion: reduce\)|"
                r':root\[data-motion="reduced"\] \.skeleton-row)\s*\{(.*?)\}',
                self.controls, flags=re.S):
            self.assertIn("animation: none", block)


# --------------------------------------------------------------------------- #
# 6. 治理文档
# --------------------------------------------------------------------------- #


class DesignDocTests(unittest.TestCase):
    def setUp(self):
        self.doc = _read(REPO / "docs" / "UI_DESIGN_SYSTEM.md")

    def test_the_doc_records_the_wave29_laws(self):
        for needle in ("Single-Primary-CTA", "类型阶梯", "四级墨色", "语义色板",
                       "间距标尺", "EmptyState", "表格工艺", "骨架屏"):
            self.assertIn(needle, self.doc, "设计系统文档没写「%s」" % needle)

    def test_the_doc_names_the_new_tokens(self):
        for token in ("--lm-text-title", "--lm-ink-1", "--lm-ink-4", "--lm-space-3",
                      "--lm-ok-fg", "--lm-danger-bg", "tabular-nums"):
            self.assertIn(token, self.doc, "文档没提令牌 %s" % token)

    def test_the_doc_explains_the_auto_height_fix(self):
        self.assertIn("grid-row: auto", self.doc)
        self.assertIn("align-self: start", self.doc)


# --------------------------------------------------------------------------- #
# 7. 版本一致性（4.3.2）
# --------------------------------------------------------------------------- #


class VersionParityTests(unittest.TestCase):
    def test_python_version(self):
        import litman  # noqa: PLC0415 - 只在需要时导入

        self.assertEqual(litman.__version__, VERSION)

    def test_pyproject_version(self):
        self.assertIn('version = "%s"' % VERSION, _read(REPO / "pyproject.toml"))

    def test_ui_package_version(self):
        data = json.loads(_read(REPO / "ui" / "package.json"))
        self.assertEqual(data["version"], VERSION)

    def test_skill_frontmatter_version(self):
        header = _read(REPO / "skills" / "reference-adjudication" / "SKILL.md").split("---", 2)[1]
        self.assertIn("version: %s" % VERSION, header)

    def test_the_packaging_release_test_asserts_the_current_version(self):
        text = _read(REPO / "tests" / "test_v30_m4_packaging_release.py")
        self.assertIn('"%s"' % VERSION, text,
                      "打包验收必须断言当前版本，不是历史版本")


# --------------------------------------------------------------------------- #
# 8. 卫生：新文件里不许出现个人路径与凭据
# --------------------------------------------------------------------------- #

#: 三条**通用**正则。把用户名与真实目录名写进测试，等于为了让断言通过而先把
#: 不该出现的东西提交了一遍——所以用正则，换个用户名、换个盘符照样拦得住。
PROFILE_PATH = re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}", re.IGNORECASE)
DRIVE_ROOT = re.compile(r"(?:^|[^A-Za-z])[D-Z]:\\", re.IGNORECASE)
SECRET_PREFIX = re.compile(r"\b(?:s[k]-|gh[p]_|AI[z]a)")


class HygieneTests(unittest.TestCase):
    def _files(self):
        return [
            COMPONENTS / "EmptyState.tsx",
            STYLES / "base.css",
            STYLES / "controls.css",
            STYLES / "workspace.css",
            STYLES / "pipeline.css",
            REPO / "docs" / "UI_DESIGN_SYSTEM.md",
            PAGES / "AcquirePage.tsx",
            PAGES / "DiscoverPage.tsx",
            PAGES / "LibraryPage.tsx",
            PAGES / "ReviewReportsPage.tsx",
        ]

    def test_no_personal_paths_or_credentials(self):
        for path in self._files():
            body = read_page_source(path)
            for name, pattern in (("profile", PROFILE_PATH), ("drive-root", DRIVE_ROOT),
                                  ("secret", SECRET_PREFIX)):
                with self.subTest(file=path.name, rule=name):
                    self.assertIsNone(pattern.search(body),
                                      "%s 里出现了 %s 形状的字符串" % (path.name, name))

    def test_this_test_file_is_clean_too(self):
        body = _read(Path(__file__).resolve())
        for name, pattern in (("profile", PROFILE_PATH), ("drive-root", DRIVE_ROOT),
                              ("secret", SECRET_PREFIX)):
            with self.subTest(rule=name):
                self.assertIsNone(pattern.search(body))

    def test_no_stylesheet_grew_past_its_ceiling(self):
        for path in sorted(STYLES.glob("*.css")):
            lines = len(_read(path).splitlines())
            with self.subTest(sheet=path.name):
                self.assertLess(lines, 700, "%s 长到 %d 行了" % (path.name, lines))

    def test_fluent_stays_under_its_own_tighter_cap(self):
        lines = len(_read(STYLES / "fluent.css").splitlines())
        self.assertLess(lines, 500, "fluent.css 长到 %d 行了" % lines)


if __name__ == "__main__":
    unittest.main()
