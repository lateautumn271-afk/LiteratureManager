"""V4.0 Wave 26 — 界面治理（文档 + 原语 + 样式天花板的机器可执行版本）。

这一份测试不测"某个功能能不能跑"，它测的是**纪律还在不在**。Wave 26 把界面从
"每加一个功能就再摆一排按钮"改成了"单行命令条 + 弹层 + 折叠栏"，这套东西最容易
在下一波被悄悄改回去：有人加一个新筛选，顺手又在标题下面摆一排药丸；有人加一张
样式表，顺手让它长到 900 行；有人在页面里补一个 `<h1>`，因为"页面看起来没标题"。

所以这里钉住四件事：

1. **文档存在且互相引用**：`docs/UI_DESIGN_SYSTEM.md` 说"应该怎么做"，
   根目录 `AGENTS.md` 说"不许做什么"，两份必须指向对方——只写一份，下一波就只
   会读到自己顺手打开的那一份。
2. **原语存在**：`PopoverMenu` / `CollapsibleBar` / `sound.ts` / `fluent.css`。
   删掉它们，`DiscoverPage` 就会退回平铺。
3. **Fluent 2 令牌与两条减弱动效入口还在**：令牌被改名不会报错，只会让某个主题
   突然出现"白色玻璃边"。
4. **Single-Header Law 与 CSS 天花板**：页面里没有 `<h1 className="page-title">`，
   每张样式表严格少于 700 行。

全程只读文件，不联网、不启服务、不碰用户目录。
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

UI = REPO / "ui" / "src"
STYLES = UI / "styles"
COMPONENTS = UI / "components"
DOCS = REPO / "docs"

DESIGN_DOC = DOCS / "UI_DESIGN_SYSTEM.md"
AGENTS_DOC = REPO / "AGENTS.md"

#: 样式表行数上限。`tests/test_v3_wave13.py` 已经守了一遍，这里再守一遍是因为
#: 那份测试按 `EXPECTED_CASCADE` 遍历——只覆盖"已被 app.css 引用"的表。这一份
#: 直接 glob 目录，新加的孤儿表也逃不掉。
CSS_CEILING = 700


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_css_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _strip_jsx_comments(text: str) -> str:
    """去掉 ``{/* … */}`` 与 ``/* … */`` 注释。

    断言"某个文案不再出现"时必须先剥注释：Wave 26 的改动点在注释里被解释过
    （"把原来独占一行的「均衡 ▾」压成一个图标"），那句话是**证据**，不是违规。
    """
    return re.sub(r"\{?/\*.*?\*/\}?", "", text, flags=re.S)


def _topbar_block(app_source: str) -> str:
    """取出 `<header className="topbar">` 到 `</header>` 之间那段。

    为什么不用"全文搜 `themes?.active`"：`App.tsx` 底下给终端坞传
    `themeKey={themes?.active ?? "win11-system"}` 是**正当**用途。只有顶栏里出现
    主题名徽章才是我们要禁的重复 chrome。
    """
    match = re.search(r'<header className="topbar">(.*?)</header>',
                      app_source, flags=re.S)
    if match is None:
        raise AssertionError("App.tsx 里找不到 <header className=\"topbar\">")
    return match.group(1)


# --------------------------------------------------------------------------- #
# 1. 文档
# --------------------------------------------------------------------------- #


class GovernanceDocTests(unittest.TestCase):
    def test_the_design_system_doc_exists_and_is_substantial(self):
        self.assertTrue(DESIGN_DOC.is_file(), "docs/UI_DESIGN_SYSTEM.md 不见了")
        body = _read(DESIGN_DOC)
        self.assertGreater(len(body), 6000, "设计系统文档被削成了一张便签")
        for heading in ("Single-Header Law", "Tier-1", "Tier-2",
                        "Fluent 2", "CSS 天花板"):
            self.assertIn(heading, body, "文档里缺少「%s」这一节" % heading)

    def test_the_root_agents_doc_exists_and_states_the_red_lines(self):
        self.assertTrue(AGENTS_DOC.is_file(), "根目录 AGENTS.md 不见了")
        body = _read(AGENTS_DOC)
        self.assertGreater(len(body), 2500)
        for token in ("zotero.sqlite", "prefs.js", "scihub", "700",
                      "PopoverMenu", "prefers-reduced-motion", "en.ts"):
            self.assertIn(token, body, "AGENTS.md 少了红线「%s」" % token)

    def test_the_two_docs_point_at_each_other(self):
        design = _read(DESIGN_DOC)
        agents = _read(AGENTS_DOC)
        self.assertIn("AGENTS.md", design, "设计系统文档没有指回 AGENTS.md")
        self.assertIn("docs/UI_DESIGN_SYSTEM.md", agents,
                      "AGENTS.md 没有指向设计系统文档")
        # 反向引用必须是真的相对路径，不是一句"见设计文档"。
        self.assertTrue((REPO / "docs" / "UI_DESIGN_SYSTEM.md").is_file())

    def test_the_design_doc_names_the_real_files(self):
        body = _read(DESIGN_DOC)
        for name in ("ui/src/styles/fluent.css", "ui/src/sound.ts",
                     "ui/src/components/PopoverMenu.tsx",
                     "ui/src/components/CollapsibleBar.tsx",
                     "tests/test_v4_ui_governance.py"):
            self.assertIn(name, body, "文档里没提「%s」，等于没有约束力" % name)

    def test_the_design_doc_states_the_css_ceiling_and_the_three_step(self):
        body = _read(DESIGN_DOC)
        self.assertIn("700", body)
        self.assertIn("EXPECTED_CASCADE", body)
        self.assertIn("app.css", body)


# --------------------------------------------------------------------------- #
# 2. 原语
# --------------------------------------------------------------------------- #


class PrimitiveTests(unittest.TestCase):
    def test_popover_menu_is_portalled_and_keyboard_closable(self):
        path = COMPONENTS / "PopoverMenu.tsx"
        self.assertTrue(path.is_file())
        body = _read(path)
        # 面板必须挂到 body：`.content` 是 container-type，fixed 后代会被它当包含块。
        self.assertIn("createPortal", body)
        self.assertIn("document.body", body)
        self.assertIn("useLayoutEffect", body, "定位必须在布局阶段算完，否则会先跳一下")
        self.assertIn('"Escape"', body)
        self.assertIn('"pointerdown"', body)
        # 动画开关：定位算完才加 `is-placed`。
        self.assertIn("is-placed", body)
        self.assertIn("export interface PopoverItem", body)
        self.assertIn("export default function PopoverMenu", body)

    def test_collapsible_bar_uses_the_grid_row_animation(self):
        path = COMPONENTS / "CollapsibleBar.tsx"
        self.assertTrue(path.is_file())
        body = _read(path)
        self.assertIn("export default function CollapsibleBar", body)
        for cls in ("collapsible-bar", "collapsible-head", "collapsible-toggle",
                    "collapsible-caret", "collapsible-title", "collapsible-summary",
                    "collapsible-badge", "collapsible-actions",
                    "collapsible-body", "collapsible-inner"):
            self.assertIn(cls, body, "折叠栏缺少类名 %s" % cls)
        self.assertIn("playSound(\"expand\")", body)
        # 收起靠 CSS 的 0fr→1fr，不靠 hidden 属性（会和 grid 动画打架）。
        self.assertNotIn("hidden={", body,
                         "不要用 hidden 属性收起：它会让 grid 行高动画无从谈起")
        # 0fr→1fr 的动画本身在 fluent.css 里，这里确认它没有被内联高度取代。
        self.assertNotIn("scrollHeight", body, "折叠不要量高度：内容一变就跳")

    def test_sound_engine_is_pure_web_audio_and_cannot_throw(self):
        path = UI / "sound.ts"
        self.assertTrue(path.is_file())
        body = _read(path)
        for name in ("configureSound", "playSound", "soundConfig", "disposeSound"):
            self.assertIn("export function %s" % name, body, "少了 %s" % name)
        self.assertIn("OscillatorNode", body)
        self.assertIn("createOscillator", body)
        self.assertIn("createGain", body)
        # 懒建：构造函数只在 ensureContext 里调，不能在模块顶层 new。
        self.assertIn("function ensureContext", body)
        self.assertIn("exponentialRampToValueAtTime", body)
        # 24ms 最小间隔 + 静音短路。
        self.assertIn("< 24", body)
        self.assertIn("if (!config.enabled || config.volume <= 0) return;", body)
        # 绝不抛异常：整个播放体包在 try 里。
        self.assertIn("} catch {", body)
        # 不允许出现音频文件引用。
        self.assertNotRegex(body, r"\.(mp3|wav|ogg)\b")

    def test_no_audio_asset_directory_was_added(self):
        offenders = []
        for suffix in ("*.mp3", "*.wav", "*.ogg"):
            offenders.extend(p.name for p in UI.rglob(suffix))
        self.assertEqual(offenders, [], "音效必须是合成的，不允许塞音频文件")


# --------------------------------------------------------------------------- #
# 3. Fluent 2 令牌与动效
# --------------------------------------------------------------------------- #


class FluentTokenTests(unittest.TestCase):
    def setUp(self):
        self.path = STYLES / "fluent.css"
        self.assertTrue(self.path.is_file(), "fluent.css 不见了")
        self.raw = _read(self.path)
        self.body = _strip_css_comments(self.raw)

    def test_the_design_tokens_are_all_defined(self):
        for token in ("--lm-ease-out", "--lm-ease-spring", "--lm-dur-fast",
                      "--lm-dur-mid", "--lm-rim", "--lm-rim-strong",
                      "--lm-shadow-card", "--lm-shadow-flyout",
                      "--lm-surface-elevated", "--lm-surface-flyout"):
            self.assertRegex(self.body, r"%s\s*:" % re.escape(token),
                             "令牌 %s 没有定义" % token)

    def test_colours_are_derived_not_hardcoded_per_theme(self):
        # 主题无关靠 color-mix()：Dracula / Win11 Dark / GitHub Light 共用一套规则。
        self.assertIn("color-mix(", self.body)
        # 允许的字面色只有三类：
        #   1. `#ffffff` / `#000000`——镜面线与阴影的混合基色，与主题无关；
        #   2. 四个**语义状态色**（成功绿、警告琥珀、危险红 ×2）——它们必须在任何
        #      主题下都是同一个含义，跟着主题变反而错。
        # 其余任何字面色都说明有人给某个主题写了专属值。
        allowed = {"#ffffff", "#000000",
                   "#35c46a", "#f5b64b",   # is-ok / is-warn 的数字着色
                   "#b3261e", "#ff9d94"}   # is-danger：浅底 / 深底两档
        literal = set(re.findall(r"#[0-9a-fA-F]{3,8}\b", self.body))
        self.assertTrue(literal <= allowed,
                        "fluent.css 里出现了主题专属色：%s" % sorted(literal - allowed))

    def test_both_reduced_motion_entry_points_exist(self):
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.body)
        self.assertIn(':root[data-motion="reduced"]', self.body)

    def test_the_surface_rim_is_applied_to_the_three_surfaces(self):
        for selector in (".card", ".popover-flyout", ".collapsible-bar"):
            self.assertIn(selector, self.body)
        self.assertIn("inset 0 1px 0 var(--lm-rim)", self.body)

    def test_the_reveal_glow_targets_only_big_targets(self):
        self.assertIn("--rx", self.body)
        self.assertIn("--ry", self.body)
        self.assertIn("radial-gradient", self.body)
        # 表格行永远没有这一层：500 行 × 1 个监听 = 滚动掉帧。
        self.assertNotRegex(self.body, r"tbody\s+tr[^{]*::after")

    def test_fluent_is_the_last_stylesheet_in_the_cascade(self):
        entry = _strip_css_comments(_read(STYLES / "app.css"))
        imports = re.findall(r'@import\s+"([^"]+)";', entry)
        self.assertEqual(imports[-1], "./fluent.css",
                         "fluent.css 必须排在最后：它是对已有规则的增强层")

    def test_fluent_stays_well_under_the_ceiling(self):
        lines = len(self.raw.splitlines())
        self.assertLess(lines, 500, "fluent.css 长到 %d 行了，该拆了" % lines)


# --------------------------------------------------------------------------- #
# 4. Single-Header Law + 去重复 chrome
# --------------------------------------------------------------------------- #


class ChromeDisciplineTests(unittest.TestCase):
    def test_no_page_declares_a_second_h1(self):
        offenders = []
        for path in sorted((UI / "pages").glob("*.tsx")):
            body = _read(path)
            if re.search(r'<h1[^>]*className="page-title"', body) or "<h1" in body:
                offenders.append(path.name)
        self.assertEqual(offenders, [], "这些页面又给自己加了一个 H1：%s" % offenders)

    def test_the_topbar_is_a_single_line_without_theme_or_count_pills(self):
        topbar = _topbar_block(_read(UI / "App.tsx"))
        self.assertNotIn("themes?.active", topbar,
                         "顶栏又出现主题名徽章了：设置里看得见，顶栏不该重复")
        self.assertEqual(topbar.count("topbar-title"), 1,
                         "顶栏只能有一个标题来源")
        # 计数只在该页需要时以一句灰字出现。
        self.assertIn("topbar-count", topbar)
        self.assertNotIn("badge", topbar.replace("attention-badge", ""),
                         "顶栏除了「待处理」提醒之外不该再有徽章")

    def test_the_topbar_height_is_the_win11_bar(self):
        base = _strip_css_comments(_read(STYLES / "base.css"))
        self.assertRegex(base, r"--lm-topbar:\s*44px")

    def test_discover_uses_the_new_primitives_instead_of_pill_rows(self):
        raw = _read(UI / "pages" / "DiscoverPage.tsx")
        self.assertIn("<PopoverMenu", raw, "筛选/布局必须收进弹层")
        self.assertIn("<CollapsibleBar", raw, "低频面板必须默认收起")
        self.assertIn("import PopoverMenu", raw)
        self.assertIn("import CollapsibleBar", raw)
        # 旧的「均衡 ▾」独立布局行必须从**渲染结果**里消失（注释里解释它是允许的）。
        self.assertNotIn("均衡 ▾", _strip_jsx_comments(raw))

    def test_every_low_frequency_control_is_inside_a_popover(self):
        body = _read(UI / "pages" / "DiscoverPage.tsx")
        # 三个高频动作留在明面上；其余都走 popover。
        self.assertIn('className="cmd-bar', body)
        self.assertIn("cmd-trigger", body)
        self.assertIn("seg-control", body)
        self.assertIn("stat-inline", body)


#: 四个常驻页面。Wave 27（Phase 2）把 26 只对「发现与导入」生效的纪律推广到全部。
PAGES = ("DiscoverPage", "LibraryPage", "AcquirePage", "ReviewReportsPage")

#: 这两页有整块的"点开才看"面板，必须用折叠条而不是常驻卡片。
COLLAPSIBLE_PAGES = ("DiscoverPage", "LibraryPage")


class AllPagesDisclosureTests(unittest.TestCase):
    """Wave 27：披露预算不是某一页的审美，是**四页共同**的界面契约。

    Wave 26 只把「发现与导入」从三行药丸改成了单行命令条，另外三页仍然顶着
    `<h2 className="page-title">` + 一摞徽章 + 一排平铺按钮。这里逐页钉住，
    免得下一次"给文献库加个按钮"又长出一行。
    """

    def test_no_four_page_renders_its_own_page_title(self):
        offenders = []
        for name in PAGES:
            body = _strip_jsx_comments(_read(UI / "pages" / ("%s.tsx" % name)))
            if 'className="page-title"' in body:
                offenders.append(name)
        self.assertEqual(offenders, [],
                         "这些页面又给自己写了一遍标题：标题的唯一来源是顶栏：%s"
                         % offenders)

    def test_every_page_imports_and_uses_the_popover(self):
        for name in PAGES:
            body = _read(UI / "pages" / ("%s.tsx" % name))
            with self.subTest(page=name):
                self.assertIn("import PopoverMenu", body,
                              "%s 没有引入 PopoverMenu：二级控件只能进弹层" % name)
                self.assertIn("<PopoverMenu", body, "%s 引入了却没用" % name)

    def test_the_dense_pages_fold_their_low_frequency_panels(self):
        for name in COLLAPSIBLE_PAGES:
            body = _read(UI / "pages" / ("%s.tsx" % name))
            with self.subTest(page=name):
                self.assertIn("import CollapsibleBar", body)
                self.assertIn("<CollapsibleBar", body)

    def test_no_page_kept_the_standalone_layout_row(self):
        for name in PAGES:
            body = _strip_jsx_comments(_read(UI / "pages" / ("%s.tsx" % name)))
            with self.subTest(page=name):
                self.assertNotIn("均衡 ▾", body,
                                 "%s 还留着独占一行的「均衡 ▾」" % name)
                self.assertIn("hideBar", body,
                              "%s 必须让页面自己画布局入口（hideBar）" % name)

    def test_every_page_has_a_single_row_command_bar(self):
        for name in PAGES:
            body = _read(UI / "pages" / ("%s.tsx" % name))
            with self.subTest(page=name):
                self.assertIn('className="cmd-bar', body)
                self.assertIn("stat-inline", body,
                              "统计数字必须是一句话（.stat-inline），不是一摞徽章")
                self.assertIn("cmd-trigger", body)

    def test_the_three_filter_pages_use_borderless_segments(self):
        for name in ("DiscoverPage", "LibraryPage", "ReviewReportsPage"):
            body = _read(UI / "pages" / ("%s.tsx" % name))
            with self.subTest(page=name):
                self.assertIn("seg-control", body, "筛选/视图切换必须是无声分段器")
        # 报告页原来把 6 个筛选摆成一排药丸；那排已经换成 `seg-control`。
        review = _strip_jsx_comments(_read(UI / "pages" / "ReviewReportsPage.tsx"))
        self.assertNotIn('className="chips"', review,
                         "报告页又摆了一排筛选药丸：它应该是分段器或弹层")


# --------------------------------------------------------------------------- #
# 5. CSS 天花板（目录级，覆盖孤儿表）
# --------------------------------------------------------------------------- #


class CssCeilingTests(unittest.TestCase):
    def test_every_stylesheet_in_the_directory_is_under_the_ceiling(self):
        sheets = sorted(STYLES.glob("*.css"))
        self.assertGreater(len(sheets), 10, "样式目录被清空了？")
        over = {path.name: len(path.read_text(encoding="utf-8").splitlines())
                for path in sheets
                if len(path.read_text(encoding="utf-8").splitlines()) >= CSS_CEILING}
        self.assertEqual(over, {}, "这些样式表超过 %d 行了：%s" % (CSS_CEILING, over))

    def test_no_stylesheet_is_a_stub(self):
        for path in sorted(STYLES.glob("*.css")):
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertGreater(lines, 3, "%s 只剩 %d 行" % (path.name, lines))


# --------------------------------------------------------------------------- #
# 6. 卫生：新文件里不许出现个人路径
# --------------------------------------------------------------------------- #

#: 三条**通用**正则，覆盖"本机个人路径"这一类东西，而不是把它们逐字写进来。
#:
#: 为什么不用黑名单字符串元组（Wave 26 的做法）：把用户名与真实目录名写进测试，
#: 等于为了让断言通过而先把不该出现的东西提交了一遍——红线是"源码里没有个人
#: 路径"，不是"个人路径只出现在一处"。正则版换个用户名、换个盘符照样拦得住。
PROFILE_PATH = re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}", re.IGNORECASE)
#: 盘符根路径：D 到 Z 的任意一个盘符后紧跟反斜杠。C 盘放过——用户目录已由上面
#: 那条单独守，而系统目录出现在文档里是无害的。
DRIVE_ROOT = re.compile(r"(?:^|[^A-Za-z])[D-Z]:\\", re.IGNORECASE)
#: 常见凭据前缀。写成字符类是为了让**这段源码本身**不触发它自己。
SECRET_PREFIX = re.compile(r"\b(?:s[k]-|gh[p]_|AI[z]a)")


def _personal_path_hits(body: str) -> list:
    hits = []
    for name, pattern in (("profile", PROFILE_PATH), ("drive-root", DRIVE_ROOT),
                          ("secret", SECRET_PREFIX)):
        match = pattern.search(body)
        if match is not None:
            hits.append("%s:%r" % (name, match.group(0)))
    return hits


class HygieneTests(unittest.TestCase):
    def _new_files(self):
        return [DESIGN_DOC, AGENTS_DOC, UI / "sound.ts",
                COMPONENTS / "PopoverMenu.tsx", COMPONENTS / "CollapsibleBar.tsx",
                STYLES / "fluent.css"]

    def test_the_new_files_carry_no_personal_paths(self):
        for path in self._new_files():
            self.assertEqual(_personal_path_hits(_read(path)), [],
                             "%s 里出现了个人路径或凭据前缀" % path.name)

    def test_the_test_files_carry_no_personal_paths_either(self):
        """本文件与 Wave 26 那一份自己也要干净：断言里写死用户名同样是泄漏。"""
        for name in ("test_v4_ui_governance.py", "test_v4_wave26.py"):
            body = _read(REPO / "tests" / name)
            self.assertEqual(_personal_path_hits(body), [],
                             "%s 里出现了个人路径或凭据前缀" % name)

    def test_the_new_files_carry_no_secrets(self):
        pattern = re.compile(r"(api[_-]?key|secret|token|password)\s*[:=]\s*['\"][^'\"]{8,}",
                             re.IGNORECASE)
        for path in self._new_files():
            self.assertIsNone(pattern.search(_read(path)),
                              "%s 里像是写死了凭据" % path.name)


if __name__ == "__main__":
    unittest.main()
