"""V4.0.1 Wave 28 — 主题解析、悬停高亮、按钮挤压与四页统一布局入口。

这一波修的**全部**是用户截图里能看见的伤，每一条都对应一个已核实的根因：

1. **主题**。`resolveBase` / `resolveTokens` 无视 `system_auto`：在深色 Windows 上
   显式选「Win11 浅色」（`base: "light"` + `system_auto: false`）仍然解析成深色，
   外观页的卡片标题还写着「深色主题」。换主题时又不清 `ui_theme_overrides`，于是
   「Dracula → Win11 浅色」把 `#252732` 叠在浅色主题上（深底深字）。再加一层兜底：
   只覆盖背景、不覆盖前景时，前景对比度跌破 WCAG AA 就整套重派生。
2. **折叠条悬停**。高亮只画在 `.collapsible-toggle` 上，在右侧 `?` 按钮之前断掉，
   两端还与外框圆角之间露出一圈缝。
3. **按钮被压成竖排**。「开始解析」在 5 列宽的输入卡里被挤到 ~36px，中文逐字折成
   「始 / 解」。
4. **布局入口四页不一致**。两页是一个光秃秃的 `⊞`，另两页藏在弹层里——用户的
   原话是"另外两页的布局按钮被删了"。报告页六个状态平铺还把统计行裁成了
   「180 条目 · 108 当前 阶」。

全程只读文件：不联网、不启服务、不碰用户目录、不写任何用户数据。
"""

from __future__ import annotations

import json
import re
import sys
import tomllib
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
PAGES = UI / "pages"
COMPONENTS = UI / "components"

CSS_CEILING = 700

#: 四个常驻页面与它们在 `App.tsx` 里的导航 id（布局登记用的键）。
PAGE_NAV = {
    "DiscoverPage": "discover",
    "LibraryPage": "library",
    "AcquirePage": "download",
    "ReviewReportsPage": "review",
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_css_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _strip_jsx_comments(text: str) -> str:
    return re.sub(r"\{?/\*.*?\*/\}?", "", text, flags=re.S)


def _rule_body(css: str, selector: str) -> str:
    """取出**所有**选择器列表里正好含 `selector` 的规则的声明（不含注释）。

    不能用"第一个前缀匹配"：`.cmd-trigger` 同时出现在 `.btn.primary, .nav-item,
    .cmd-trigger { … }` 这类分组规则里，只看第一条会拿错块。同一个选择器也可能
    被拆成多条规则各写一半声明——判断"这个选择器最终有没有这条属性"必须把它们
    拼起来看。
    """
    clean = _strip_css_comments(css)
    chunks = []
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", clean):
        selectors = [part.strip() for part in match.group(1).split(",")]
        if selector in selectors:
            chunks.append(match.group(2))
    if not chunks:
        raise AssertionError("样式表里找不到规则 %s" % selector)
    return "\n".join(chunks)


# --------------------------------------------------------------------------- #
# 1. 主题：`system_auto` 才是"跟随系统"的开关
# --------------------------------------------------------------------------- #


class ThemeSystemAutoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = _read(UI / "theme.ts")
        cls.body = _strip_jsx_comments(cls.raw)

    def test_the_follow_system_gate_is_explicit(self):
        self.assertIn("function followsSystem", self.body)
        self.assertRegex(self.body, r"Boolean\(theme\.system_auto\)\s*&&\s*prefersDark")

    def test_resolve_base_never_consults_the_os_for_a_fixed_theme(self):
        block = self.body[self.body.index("export function resolveBase"):]
        block = block[:block.index("}")]
        self.assertIn("followsSystem(theme, prefersDark)", block)
        # 旧实现直接读 prefersDark：显式选浅色也会被翻成深色。
        self.assertNotRegex(block, r"\?\s*prefersDark\s*\?\s*\"dark\"")

    def test_resolve_tokens_uses_the_same_gate(self):
        block = self.body[self.body.index("export function resolveTokens"):]
        block = block[:block.index("}")]
        self.assertIn("followsSystem(theme, prefersDark)", block)
        self.assertNotRegex(block, r"\|\|\s*prefersDark\s*\)")

    def test_the_appearance_page_labels_the_real_base(self):
        body = _strip_jsx_comments(_read(PAGES / "ThemePage.tsx"))
        self.assertIn("Boolean(theme.system_auto) && systemDark", body)
        self.assertNotIn("theme.base === \"dark\" || systemDark)", body)

    def test_the_typing_draft_is_dropped_when_the_theme_changes(self):
        body = _read(PAGES / "ThemePage.tsx")
        self.assertIn("setTyping({})", body)
        block = body[body.index("setTyping({})"):]
        self.assertIn("}, [active]);", block[:400],
                      "草稿必须跟着主题切换清空，否则色板显示的是上一套主题的值")


class ThemeServerParityTests(unittest.TestCase):
    """服务端首帧与前端必须是**同一行规则**，否则用户先看到 A 配色再跳到 B。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.body = _read(SRC / "litman" / "server" / "themes.py")

    def test_the_boot_theme_honours_system_auto(self):
        block = self.body[self.body.index("def resolve_effective_theme"):]
        block = block[:block.index("def _safe_declaration")]
        self.assertIn('system_auto = bool(theme.get("system_auto"))', block)
        self.assertIn("follows = system_auto and prefers_dark", block)
        self.assertRegex(block, r"resolved = \"dark\" if base == \"dark\" or follows else \"light\"")
        self.assertRegex(block, r"if isinstance\(tokens_dark, dict\) and \(base == \"dark\" or follows\)")

    def test_the_contrast_guard_is_mirrored_on_the_server(self):
        block = self.body[self.body.index("def resolve_effective_theme"):]
        block = block[:block.index("def _safe_declaration")]
        self.assertIn("MIN_READABLE_CONTRAST", block)
        self.assertIn("MIN_READABLE_CONTRAST = 4.5", self.body)

    def test_a_fixed_light_theme_stays_light_on_dark_windows(self):
        from litman.portable import PortableConfig
        from litman.server.themes import resolve_effective_theme

        fixed_light = {
            "id": "win11-light", "base": "light", "system_auto": False,
            "tokens": {"--lm-bg": "#f3f3f3", "--lm-fg": "#1b1b1b"},
            "tokens_dark": {"--lm-bg": "#202020", "--lm-fg": "#ffffff"},
        }
        resolved = resolve_effective_theme(fixed_light, PortableConfig(), prefers_dark=True)
        self.assertEqual(resolved["base"], "light")
        self.assertEqual(resolved["tokens"]["--lm-bg"], "#f3f3f3")

    def test_a_system_theme_still_follows_dark_windows(self):
        from litman.portable import PortableConfig
        from litman.server.themes import resolve_effective_theme

        auto = {
            "id": "win11-system", "base": "light", "system_auto": True,
            "tokens": {"--lm-bg": "#f3f3f3", "--lm-fg": "#1b1b1b"},
            "tokens_dark": {"--lm-bg": "#202020", "--lm-fg": "#ffffff"},
        }
        resolved = resolve_effective_theme(auto, PortableConfig(), prefers_dark=True)
        self.assertEqual(resolved["base"], "dark")
        self.assertEqual(resolved["tokens"]["--lm-bg"], "#202020")


# --------------------------------------------------------------------------- #
# 2. 换主题必须清掉自定义配色 + 背景覆盖的对比度兜底
# --------------------------------------------------------------------------- #


class ThemeSwitchClearsOverridesTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _read(UI / "App.tsx")
        cls.theme = _read(UI / "theme.ts")

    def test_selecting_a_theme_resets_the_custom_colours(self):
        block = self.app[self.app.index("const selectTheme = useCallback"):]
        block = block[:block.index("}, [loadThemes, settings?.ui_theme_overrides, t]);")]
        self.assertIn("ui_theme_overrides: {}", block)
        self.assertIn("/api/settings/ui", block)

    def test_apply_theme_clears_tokens_the_new_theme_does_not_define(self):
        block = self.theme[self.theme.index("export function applyTheme"):]
        block = block[:block.index("root.style.setProperty(name, value)")]
        self.assertIn("root.style.removeProperty(name)", block)
        self.assertIn("if (name in tokens) continue;", block)
        # 字体是用户偏好，不是主题令牌：不能被清掉。
        self.assertIn('"--lm-font"', block)

    def test_a_light_background_override_re_derives_a_readable_foreground(self):
        block = self.theme[self.theme.index("export function deriveTokens"):]
        self.assertIn("MIN_READABLE_CONTRAST", block)
        self.assertIn("if (bg && !fg)", block)
        self.assertIn("contrastRatio(currentFg, bg) < MIN_READABLE_CONTRAST", block)
        # 前景必须整套重派生：弱化文字、边框、终端文字一个都不能留旧值。
        for token in ("--lm-fg", "--lm-fg-muted", "--lm-border", "--lm-terminal-fg"):
            with self.subTest(token=token):
                self.assertIn('next["%s"]' % token, block)

    def test_the_threshold_is_wcag_aa_body_text(self):
        self.assertIn("export const MIN_READABLE_CONTRAST = 4.5;", self.theme)

    def test_the_contrast_maths_still_reports_black_on_white_as_readable(self):
        from litman.server.themes import contrast_ratio, parse_hex

        white = parse_hex("#ffffff")
        ink = parse_hex("#0b0d10")
        self.assertGreater(contrast_ratio(white, ink), 4.5)
        # 白底配白字必须被判定为不可读（兜底才有意义）。
        self.assertLess(contrast_ratio(white, white), 4.5)


# --------------------------------------------------------------------------- #
# 3. 折叠条悬停：整行铺满，边缘无缺口
# --------------------------------------------------------------------------- #


class CollapsibleHoverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = _read(STYLES / "fluent.css")
        cls.body = _strip_css_comments(cls.raw)

    def test_the_head_owns_the_hover_fill(self):
        head = _rule_body(self.raw, ".collapsible-head:hover")
        self.assertIn("color-mix(", head)
        self.assertIn("var(--lm-fg)", head)
        # 高亮必须挂在**整行**上，而不是只挂在左侧的按钮上。
        self.assertNotIn(".collapsible-head:hover .collapsible-toggle", self.raw)

    def test_the_toggle_no_longer_paints_its_own_hover(self):
        toggle = _rule_body(self.raw, ".collapsible-toggle:hover")
        self.assertIn("background: transparent", toggle,
                      "两层悬停色会叠成一块更深的矩形，两端仍然露缝")

    def test_the_head_has_no_inner_padding_left_or_right(self):
        head = _rule_body(self.raw, ".collapsible-head")
        self.assertRegex(head, r"padding:\s*0\s*;",
                         "head 上有内边距，高亮矩形就与外框之间留出一圈缝")
        self.assertNotIn("padding: 0 8px", head)

    def test_the_toggle_drops_its_inner_radius(self):
        toggle = _rule_body(self.raw, ".collapsible-toggle")
        self.assertRegex(toggle, r"border-radius:\s*0\s*;",
                         "内层圆角会在高亮矩形两端切出缺口；圆角交给外框裁")

    def test_the_bar_clips_its_own_corners(self):
        bar = _rule_body(self.raw, ".collapsible-bar")
        self.assertIn("overflow: hidden", bar)

    def test_the_actions_keep_their_right_gap_without_padding_the_head(self):
        actions = _rule_body(self.raw, ".collapsible-actions")
        self.assertIn("padding-right", actions)

    def test_the_hover_transition_is_fluent(self):
        head = _rule_body(self.raw, ".collapsible-head")
        self.assertIn("--lm-dur-fast", head)
        self.assertIn("--lm-ease-out", head)

    def test_the_component_still_keeps_every_class_the_design_doc_names(self):
        body = _read(COMPONENTS / "CollapsibleBar.tsx")
        for cls in ("collapsible-bar", "collapsible-head", "collapsible-toggle",
                    "collapsible-actions", "collapsible-body", "collapsible-inner"):
            with self.subTest(cls=cls):
                self.assertIn(cls, body)


# --------------------------------------------------------------------------- #
# 4. 按钮标签永远不许被压成竖排
# --------------------------------------------------------------------------- #


class NoCrushedLabelsTests(unittest.TestCase):
    def test_every_button_family_is_nowrap_and_unshrinkable(self):
        controls = _read(STYLES / "controls.css")
        for selector in (".btn", ".btn.primary"):
            with self.subTest(selector=selector):
                body = _rule_body(controls, selector)
                self.assertIn("white-space: nowrap", body)
                self.assertIn("flex-shrink: 0", body)

        fluent = _read(STYLES / "fluent.css")
        for selector in (".cmd-trigger", ".popover-anchor", ".seg-control",
                         ".seg-control button"):
            with self.subTest(selector=selector):
                body = _rule_body(fluent, selector)
                self.assertIn("flex-shrink: 0", body)
        for selector in (".cmd-trigger", ".popover-anchor", ".seg-control button"):
            with self.subTest(selector=selector):
                self.assertIn("white-space: nowrap", _rule_body(fluent, selector))

    def test_icon_buttons_cannot_be_squeezed_either(self):
        shell = _read(STYLES / "shell.css")
        self.assertIn("flex: 0 0 auto", _rule_body(shell, ".icon-btn"))

    def test_the_command_bar_wraps_instead_of_clipping_text(self):
        body = _rule_body(_read(STYLES / "fluent.css"), ".cmd-bar")
        self.assertIn("flex-wrap: wrap", body,
                      "nowrap + overflow:hidden 会把统计行从半个汉字中间截断")
        self.assertNotIn("overflow: hidden", body)

    def test_the_discover_input_row_shrinks_the_path_box_first(self):
        discover = _read(STYLES / "discover.css")
        self.assertIn("flex-wrap: wrap", _rule_body(discover, ".discover-cmd"))
        grow = _rule_body(discover, ".discover-cmd > .search.is-grow")
        self.assertIn("flex: 1 1 140px", grow)
        self.assertIn("min-width: 0", grow)

    def test_the_discover_page_uses_that_row(self):
        body = _strip_jsx_comments(read_page_source(PAGES / "DiscoverPage.tsx"))
        self.assertIn('className="cmd-bar discover-cmd"', body)
        # 「开始解析」仍然是一个完整的 `.btn.primary`。
        self.assertIn('className="btn primary"', body)
        self.assertIn('t("开始解析")', body)

    def test_the_zotero_module_grows_with_its_content(self):
        """Zotero 折叠条收起时不该在「解析结果」上方留一块死空白。"""
        body = read_page_source(PAGES / "DiscoverPage.tsx")
        block = body[body.index('id: "zotero"'):]
        block = block[:block.index('id: "results"')]
        self.assertIn("autoHeight: true", block)

    def test_auto_height_is_honoured_by_the_grid_css(self):
        workspace = _read(STYLES / "workspace.css")
        self.assertIn(".grid-cell.is-auto-height", workspace)
        cell = _rule_body(workspace, ".grid-cell.is-auto-height")
        self.assertIn("height: auto", cell)


# --------------------------------------------------------------------------- #
# 5. 四页共用一个布局入口
# --------------------------------------------------------------------------- #


class UnifiedLayoutEntryTests(unittest.TestCase):
    def test_the_registry_component_exists_and_renders_one_popover(self):
        path = COMPONENTS / "LayoutRegistry.tsx"
        self.assertTrue(path.is_file(), "四页共用的布局入口必须是一个独立组件")
        body = read_page_source(path)
        self.assertIn("export function LayoutRegistryProvider", body)
        self.assertIn("export function useLayoutSlot", body)
        self.assertIn("export function LayoutMenu", body)
        # 切换只走网格自己的 choosePreset，页面不自己拼布局。
        self.assertIn("choose: (id: string) => void", body)
        self.assertIn('label={t("布局")}', body)
        self.assertIn("LayoutGrid size={14}", body)
        # 重置入口也在同一个弹层里。
        self.assertIn('t("重置布局")', body)

    def test_the_topbar_draws_it_next_to_the_terminal_toggle(self):
        app = _read(UI / "App.tsx")
        topbar = re.search(r'<header className="topbar">(.*?)</header>', app, flags=re.S)
        self.assertIsNotNone(topbar, "找不到顶栏")
        block = topbar.group(1)
        self.assertIn("<LayoutMenu page={nav} />", block)
        # 必须在终端按钮之前：位置四页完全一致。
        self.assertLess(block.index("<LayoutMenu"), block.index("SquareTerminal"))
        self.assertIn("<LayoutRegistryProvider>", app)
        self.assertIn("</LayoutRegistryProvider>", app)

    def test_every_page_registers_its_presets_and_draws_nothing_itself(self):
        for name, nav in PAGE_NAV.items():
            raw = read_page_source(PAGES / ("%s.tsx" % name))
            body = _strip_jsx_comments(raw)
            with self.subTest(page=name):
                self.assertIn("import { useLayoutSlot }", raw)
                self.assertIn("useLayoutSlot({", body)
                self.assertIn('page: "%s"' % nav, body)
                # 切换仍然只有一条实现路径：网格的 choosePreset。
                self.assertIn("gridRef.current?.choosePreset(preset.id)", body)
                self.assertIn("hideBar", body)
                # 页面自己不再画布局触发器（那是顶栏的活）。
                self.assertNotIn('label={t("布局")}', body)

    def test_the_presets_still_come_from_the_grid_handle(self):
        for name in PAGE_NAV:
            body = read_page_source(PAGES / ("%s.tsx" % name))
            with self.subTest(page=name):
                self.assertIn("useRef<GridHandle>(null)", body)
                self.assertIn("onPresetChange={setGridPreset}", body)


class ReviewToolbarOverflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = _read(PAGES / "ReviewReportsPage.tsx")
        cls.body = _strip_jsx_comments(cls.raw)

    def test_only_three_concise_segments_stay_on_the_bar(self):
        self.assertIn("const PRIMARY_FILTERS", self.body)
        block = self.body[self.body.index("const PRIMARY_FILTERS"):]
        block = block[:block.index("];")]
        self.assertIn('label: "需关注"', block)
        self.assertIn('label: "全部"', block)
        self.assertIn('label: "失败"', block)
        # 六个同权重按钮会把统计行挤掉半个字。
        self.assertEqual(block.count('{ id: "'), 3)

    def test_the_raw_status_codes_live_in_one_filter_popover(self):
        self.assertIn("const DETAIL_FILTERS", self.body)
        self.assertIn('label={t("筛选")}', self.body)
        self.assertIn("active={detailFilterActive}", self.body)
        for state in ("NEED_REVIEW", "NEED_APPROVAL", "SUCCESS"):
            with self.subTest(state=state):
                self.assertIn('id: "%s"' % state, self.body)

    def test_the_stats_line_is_still_one_quiet_sentence(self):
        self.assertIn('className="stat-inline"', self.body)
        self.assertIn("counts.total", self.body)
        self.assertIn("counts.shown", self.body)

    def test_the_segment_control_keeps_its_tab_semantics(self):
        self.assertIn('role="tab"', self.body)
        self.assertIn("aria-selected={filter === item.id}", self.body)


# --------------------------------------------------------------------------- #
# 6. 跨页审计：浅色主题可读性与样式天花板
# --------------------------------------------------------------------------- #


class CrossPageHygieneTests(unittest.TestCase):
    def test_every_stylesheet_stays_under_the_ceiling(self):
        over = {}
        for path in sorted(STYLES.glob("*.css")):
            lines = len(_read(path).splitlines())
            if lines >= CSS_CEILING:
                over[path.name] = lines
        self.assertEqual(over, {}, "这些样式表超过 %d 行了：%s" % (CSS_CEILING, over))

    def test_library_css_did_not_grow(self):
        """library.css 只剩 5 行余量：一个字节都不该再往里塞。"""
        lines = len(_read(STYLES / "library.css").splitlines())
        self.assertLessEqual(lines, 695, "library.css 长到 %d 行了" % lines)

    def test_fluent_still_refuses_theme_specific_colours(self):
        body = _strip_css_comments(_read(STYLES / "fluent.css"))
        allowed = {"#ffffff", "#000000", "#35c46a", "#f5b64b", "#b3261e", "#ff9d94"}
        literal = set(re.findall(r"#[0-9a-fA-F]{3,8}\b", body))
        self.assertTrue(literal <= allowed,
                        "fluent.css 里出现了主题专属色：%s" % sorted(literal - allowed))

    def test_every_surface_still_derives_from_theme_tokens(self):
        body = _strip_css_comments(_read(STYLES / "fluent.css"))
        for selector in (".seg-control", ".collapsible-head:hover",
                         ".popover-anchor", ".stat-inline"):
            with self.subTest(selector=selector):
                self.assertIn(selector, body)
        self.assertIn("color-mix(in srgb, var(--lm-fg) 6%, transparent)", body)

    def test_both_reduced_motion_entries_are_still_present(self):
        body = _strip_css_comments(_read(STYLES / "fluent.css"))
        self.assertIn("@media (prefers-reduced-motion: reduce)", body)
        self.assertIn(':root[data-motion="reduced"]', body)

    def test_the_new_chinese_strings_are_in_the_dictionary(self):
        en = _read(UI / "i18n" / "en.ts")
        self.assertIn('"重置布局"', en)
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', en, re.MULTILINE)
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(duplicates, [])

    def test_the_wave28_files_carry_no_personal_paths_or_secrets(self):
        profile = re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}", re.IGNORECASE)
        drive = re.compile(r"(?:^|[^A-Za-z])[D-Z]:\\", re.IGNORECASE)
        secret = re.compile(r"\b(?:s[k]-|gh[p]_|AI[z]a)")
        files = [UI / "theme.ts", PAGES / "ThemePage.tsx", UI / "App.tsx",
                 COMPONENTS / "LayoutRegistry.tsx", COMPONENTS / "CollapsibleBar.tsx",
                 PAGES / "ReviewReportsPage.tsx", PAGES / "DiscoverPage.tsx",
                 PAGES / "LibraryPage.tsx", PAGES / "AcquirePage.tsx",
                 STYLES / "fluent.css", STYLES / "controls.css",
                 STYLES / "discover.css", STYLES / "shell.css",
                 SRC / "litman" / "server" / "themes.py",
                 REPO / "tests" / "test_v4_wave28.py"]
        for path in files:
            body = read_page_source(path)
            with self.subTest(file=path.name):
                self.assertIsNone(profile.search(body), "%s 里出现了用户目录" % path.name)
                self.assertIsNone(drive.search(body), "%s 里出现了盘符根路径" % path.name)
                self.assertIsNone(secret.search(body), "%s 里出现了凭据前缀" % path.name)

    def test_no_batch_disk_delete_surface_appeared(self):
        for name in PAGE_NAV:
            body = read_page_source(PAGES / ("%s.tsx" % name))
            with self.subTest(page=name):
                for forbidden in ("批量删除", "删除所选", "batch_delete",
                                  "/api/library/files/delete"):
                    self.assertNotIn(forbidden, body)

    def test_no_page_writes_zotero_state(self):
        for path in list(PAGES.glob("*.tsx")) + [UI / "App.tsx"]:
            body = read_page_source(path)
            with self.subTest(file=path.name):
                self.assertNotRegex(body, r"open\([^)]*zotero\.sqlite[^)]*['\"]w")
                self.assertNotRegex(body, r"open\([^)]*prefs\.js[^)]*['\"]w")


# --------------------------------------------------------------------------- #
# 7. 4.0.1 版本一致性
# --------------------------------------------------------------------------- #


class ReleaseParityTests(unittest.TestCase):
    def test_the_python_package_reports_four_zero_one(self):
        import litman  # noqa: PLC0415

        self.assertEqual(litman.__version__, "4.4.0")

    def test_pyproject_agrees_and_still_says_v4(self):
        data = tomllib.loads(_read(REPO / "pyproject.toml"))
        self.assertEqual(data["project"]["version"], "4.4.0")
        self.assertIn("v4.0", data["project"]["description"])

    def test_the_ui_package_agrees(self):
        self.assertEqual(json.loads(_read(REPO / "ui" / "package.json"))["version"], "4.4.0")

    def test_the_skill_header_follows_the_release(self):
        header = _read(REPO / "skills" / "reference-adjudication" / "SKILL.md").split("---", 2)[1]
        self.assertIn("version: 4.4.0", header)


if __name__ == "__main__":
    unittest.main()
