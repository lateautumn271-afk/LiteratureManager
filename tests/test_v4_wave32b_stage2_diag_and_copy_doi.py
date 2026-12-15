"""V4.2 Wave 32B — Stage-2 诊断子行不撞车 + Stage-3 右键复制 DOI。

两个都是**真实线上现象**钉出来的修复，不是审美偏好：

1. **Stage-2 展开详情文字重叠、标题列只剩一个字**。根因是 CSS 类名撞车：
   `pages.css`（`app.css` 里排在 `pipeline.css` **之后**）早已为设置页的环境自检
   定义了 `.diag-row { display: flex }`，而 Wave 31B 给 Stage-2 的展开子行起了
   同名类。`<tr>` 变成 flex 容器之后两件事同时坏掉：
   - `<td colSpan={5}>` 被 block 化并塞进第 1 列，DOI 列被整条路径撑宽，
     标题列被挤到只剩 ~15px（一个「标」字）；
   - `controls.css` 的 `.table tbody td { height: 36px }` 在 `table-cell` 里只是
     最小高度，在 block/flex item 里却是硬高度，11 条逐源尝试溢出 36px 盒子后
     直接重绘盖在下面几行上，完全无法阅读。
   修复必须同时给出：`display: table-row`（还原表格行）、`height: auto`
   （压过 36px）、`vertical-align: top`，以及改名后的类名。

2. **Stage-3 待补齐列表不能复制 DOI**。补齐工作流里最高频的动作就是"把这几条
   DOI 贴到别处"，而原来右键只有「从待补齐列表移除」。现在单行有「复制 DOI」，
   勾选 ≥2 条时顶部出现「复制已选 DOI (n)」，结构与 `LibraryPage.tsx` 完全统一：
   批量动作 → 分隔线 → 单行动作。

全程只读文件，不联网、不启服务、不碰用户目录、不写任何用户数据。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
from tests.ui_source import read_page_source  # noqa: E402
UI = REPO / "ui" / "src"
STYLES = UI / "styles"
PAGES = UI / "pages"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_css_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _strip_jsx_comments(text: str) -> str:
    """剥掉 ``{/* … */}`` 与 ``/* … */``。

    断言"某个类名不该再出现"时必须先剥注释：改名理由就写在注释里，那句话是
    **证据**，不是违规。
    """
    return re.sub(r"\{?/\*.*?\*/\}?", "", text, flags=re.S)


def _rule(css: str, selector: str) -> str:
    """按花括号配平扫描，取出选择器列表里**正好**含 ``selector`` 的规则体。

    不用正则：查 ``.stage2-diag-row`` 时前缀匹配会先撞上
    ``.table tbody tr.stage2-diag-row > td``，分组选择器后面跟的是逗号而不是花括号。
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
        if any(part.strip() == selector for part in head.split(",")):
            return body
    raise AssertionError("样式表里找不到规则 %s" % selector)


# --------------------------------------------------------------------------- #
# 1. Stage-2 诊断子行：类名不撞车 + 表格行契约
# --------------------------------------------------------------------------- #


class Stage2DiagRowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.acquire = read_page_source(PAGES / "AcquirePage.tsx")
        cls.acquire_jsx = _strip_jsx_comments(cls.acquire)
        # Wave 50A 把 pipeline.css 的尾部（Stage-3 / Stage-2 诊断子行）拆成了
        # stage3.css：这些规则现在住在那里，断言跟着搬家，**一个字都没删**。
        cls.pipeline = _strip_css_comments(_read(STYLES / "stage3.css"))
        cls.pages = _strip_css_comments(_read(STYLES / "pages.css"))

    def test_the_settings_page_diagonal_row_is_untouched(self):
        """设置页的 `.diag-row` 一行都不许动——撞车的是我们，不是它。"""
        body = _rule(self.pages, ".diag-row")
        self.assertIn("display: flex", body,
                      "pages.css 的 .diag-row 仍然必须是 flex 行（设置页环境自检）")
        self.assertIn("align-items: center", body)
        self.assertIn("min-height: 28px", body)

    def test_the_stage2_subrow_no_longer_uses_the_colliding_class(self):
        self.assertNotIn('className="diag-row"', self.acquire_jsx,
                         "Stage-2 子行还在用会撞 pages.css 的类名")
        self.assertIn('className="stage2-diag-row"', self.acquire_jsx)

    def test_the_pipeline_stylesheet_no_longer_styles_the_colliding_class(self):
        self.assertNotIn(".diag-row", self.pipeline,
                         "Stage-2 诊断所在的样式表里不能再有 .diag-row：它会和 pages.css 抢同一批元素")

    def test_the_subrow_is_forced_back_to_a_real_table_row(self):
        body = _rule(self.pipeline, ".table tbody tr.stage2-diag-row")
        self.assertIn("display: table-row", body,
                      "缺了它，pages.css 的 display: flex 会把 <tr> 变成 flex 容器")

    def test_the_subrow_cell_overrides_the_fixed_row_height(self):
        body = _rule(self.pipeline, ".table tbody tr.stage2-diag-row > td")
        self.assertIn("height: auto", body,
                      "controls.css 的 .table tbody td { height: 36px } 在 block 化的 td 里是硬高度")
        self.assertIn("vertical-align: top", body)
        self.assertRegex(body, r"padding:\s*8px 12px 10px 26px")
        self.assertIn("box-shadow: inset 2px 0 0 var(--lm-border)", body)

    def test_the_subrow_does_not_flicker_on_hover(self):
        body = _rule(self.pipeline, ".table tbody tr.stage2-diag-row:hover > td")
        self.assertIn("background:", body,
                      "controls.css 的 .table tbody tr:hover td 会给它再刷一层悬停色")

    def test_the_detail_text_wraps_long_paths(self):
        body = _rule(self.pipeline, ".diag-detail")
        self.assertIn("white-space: normal", body)
        self.assertIn("overflow-wrap: anywhere", body,
                      "长临时文件路径不换行会把整张表横向撑爆")
        self.assertRegex(body, r"line-height:\s*1\.45")


class Stage2ColumnWidthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.acquire_jsx = _strip_jsx_comments(read_page_source(PAGES / "AcquirePage.tsx"))
        # Wave 50A 把 pipeline.css 的尾部（Stage-3 / Stage-2 诊断子行）拆成了
        # stage3.css：这些规则现在住在那里，断言跟着搬家，**一个字都没删**。
        cls.pipeline = _strip_css_comments(_read(STYLES / "stage3.css"))

    def test_the_doi_cell_is_capped_and_the_title_cell_has_a_floor(self):
        doi = _rule(self.pipeline, ".stage2-results .table td.c-doi")
        self.assertRegex(doi, r"max-width:\s*\d+px",
                         "DOI 列不封顶就会把标题列挤扁")
        title = _rule(self.pipeline, ".stage2-results .table td.c-title")
        self.assertRegex(title, r"min-width:\s*\d+px",
                         "标题列没有保底宽度，窄栏下会缩成一个字")

    def test_the_stage2_doi_cell_actually_carries_the_class(self):
        """规则存在 ≠ 生效：Wave 29 就栽在 `.table td.c-title` 没有任何页面用。"""
        self.assertIn('className="mono ellip c-doi"', self.acquire_jsx)

    def test_the_stage2_table_still_scrolls_horizontally_as_a_fallback(self):
        body = _rule(self.pipeline, ".grid-cell.is-auto-height .table-wrap.stage2-results")
        self.assertIn("overflow: auto", body)
        self.assertIn("max-height:", body)

    def test_the_stage2_header_has_the_five_expected_columns(self):
        head = re.search(
            r'<div className="table-wrap stage2-results">.*?</thead>', self.acquire_jsx, re.S)
        self.assertIsNotNone(head, "Stage-2 结果表不见了")
        inner = head.group(0)
        for needle in ("<th>DOI</th>", 'className="c-status">{t("状态")}',
                       'className="c-status">{t("阶段")}',
                       'className="c-reason">{t("原因")}', "<th>{t(\"标题\")}</th>"):
            with self.subTest(needle=needle):
                self.assertIn(needle, inner)

    def test_the_subrow_spans_all_five_columns(self):
        self.assertIn("<td colSpan={5}>", self.acquire_jsx,
                      "诊断子行必须跨满 5 列，否则它会挤进第 1 列")


# --------------------------------------------------------------------------- #
# 2. Stage-3 右键菜单：复制 DOI（单行 + 多选）
# --------------------------------------------------------------------------- #


class Stage3CopyDoiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.acquire = read_page_source(PAGES / "AcquirePage.tsx")
        cls.acquire_jsx = _strip_jsx_comments(cls.acquire)
        cls.en = _read(UI / "i18n" / "en.ts")

    def test_the_single_row_entry_exists_and_is_disabled_without_a_doi(self):
        block = re.search(r"const unresolvedMenu = useCallback\((.*?)\n  \);",
                          self.acquire, re.S)
        self.assertIsNotNone(block, "unresolvedMenu 不见了")
        inner = block.group(1)
        self.assertIn('label: t("复制 DOI")', inner)
        self.assertIn("disabled: !String(doi ?? \"\").trim()", inner,
                      "空 DOI 必须 disabled，而不是点了没反应")

    def test_the_single_row_entry_uses_the_clipboard_helper_and_sound(self):
        self.assertIn("const ok = await copyText(value);", self.acquire_jsx)
        self.assertIn('playSound(ok ? "tap" : "warn");', self.acquire_jsx)

    def test_the_batch_entry_appears_only_for_two_or_more_selections(self):
        block = re.search(r"const unresolvedMenu = useCallback\((.*?)\n  \);",
                          self.acquire, re.S)
        inner = block.group(1)
        self.assertIn("if (selectedVisible.length >= 2)", inner,
                      "只勾 1 条时不该出现批量动作：作用域会变得含糊")
        self.assertIn('label: t("复制已选 DOI ({n})", { n: selectedVisible.length })', inner)

    def test_the_batch_copy_collects_in_visible_order_and_dedupes(self):
        block = re.search(r"const copySelectedDois = useCallback\(async \(\) => \{(.*?)\n  \}, \[",
                          self.acquire, re.S)
        self.assertIsNotNone(block, "copySelectedDois 不见了")
        inner = block.group(1)
        self.assertIn("visibleItems.forEach", inner,
                      "必须按 visibleItems 顺序收集，而不是按勾选先后")
        self.assertIn("dismissSelected.has(item.job_item_id)", inner)
        self.assertIn("if (doi) seen.add(doi);", inner, "空 DOI 必须丢掉")
        self.assertIn('await copyText(dois.join("\\n"))', inner, "一行一个")

    def test_the_batch_copy_says_so_when_nothing_has_a_doi(self):
        block = re.search(r"const copySelectedDois = useCallback\(async \(\) => \{(.*?)\n  \}, \[",
                          self.acquire, re.S)
        inner = block.group(1)
        self.assertIn('if (!dois.length)', inner)
        self.assertIn('playSound("warn")', inner)
        self.assertIn("onNotice(", inner, "全无 DOI 时必须说出来，不能安静地跳过去")

    def test_the_batch_actions_are_separated_from_the_single_row_actions(self):
        block = re.search(r"const unresolvedMenu = useCallback\((.*?)\n  \);",
                          self.acquire, re.S)
        inner = block.group(1)
        self.assertIn("separatorBefore: batch.length > 0", inner,
                      "批量动作与单行动作之间必须有分隔线，否则作用域看不出来")
        self.assertIn("return [...batch, ...single];", inner,
                      "顺序必须是 批量 → 分隔线 → 单行")

    def test_batch_dismiss_only_offered_on_a_checked_row(self):
        block = re.search(r"const unresolvedMenu = useCallback\((.*?)\n  \);",
                          self.acquire, re.S)
        inner = block.group(1)
        self.assertIn("if (rowChecked)", inner,
                      "右键未勾选行时给「移除已选」会把没点过的行算进批次")

    def test_the_context_menu_is_wired_with_the_row_doi(self):
        self.assertIn("unresolvedMenu(rowId, item.doi)", self.acquire_jsx)

    def test_the_previous_entry_survives(self):
        """旧能力不许被这次增强带走（`test_v3_wave25` / `test_v4_wave27` 也盯着它）。"""
        self.assertIn("从待补齐列表移除", self.acquire)
        self.assertIn("unresolvedMenu", self.acquire)


class Wave32BI18nTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.en = _read(UI / "i18n" / "en.ts")

    def test_every_new_key_exists_exactly_once(self):
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', self.en, re.MULTILINE)
        for key in ("复制已选 DOI ({n})", "复制 DOI", "已复制 {n} 条 DOI",
                    "复制失败：剪贴板不可用", "移除已选 ({n})", "从待补齐列表移除"):
            with self.subTest(key=key):
                self.assertEqual(keys.count(key), 1, "%s 必须恰好出现一次" % key)

    def test_no_duplicate_keys_anywhere(self):
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', self.en, re.MULTILINE)
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(duplicates, [])


# --------------------------------------------------------------------------- #
# 3. 样式表天花板与卫生
# --------------------------------------------------------------------------- #


class StylesheetCeilingTests(unittest.TestCase):
    def test_every_stylesheet_stays_under_the_ceiling(self):
        over = {}
        for path in sorted(STYLES.glob("*.css")):
            lines = len(_read(path).splitlines())
            if lines >= 700:
                over[path.name] = lines
        self.assertEqual(over, {}, "这些样式表到 700 行了：%s" % over)

    def test_fluent_stays_under_its_own_tighter_cap(self):
        lines = len(_read(STYLES / "fluent.css").splitlines())
        self.assertLess(lines, 500, "fluent.css 长到 %d 行了" % lines)

    def test_library_stylesheet_did_not_grow(self):
        lines = len(_read(STYLES / "library.css").splitlines())
        self.assertLessEqual(lines, 695, "library.css 已经在 695 行，不许再塞")


class HygieneTests(unittest.TestCase):
    PROFILE_PATH = re.compile(r"[A-Za-z]:\\{1,2}Users\\{1,2}", re.IGNORECASE)
    SECRET_PREFIX = re.compile(r"\b(?:s[k]-|gh[p]_|AI[z]a)")

    def test_no_personal_paths_or_credentials_in_the_touched_files(self):
        for path in (PAGES / "AcquirePage.tsx", STYLES / "pipeline.css",
                     UI / "i18n" / "en.ts"):
            body = read_page_source(path)
            for name, pattern in (("profile", self.PROFILE_PATH),
                                  ("secret", self.SECRET_PREFIX)):
                with self.subTest(file=path.name, rule=name):
                    self.assertIsNone(pattern.search(body),
                                      "%s 里出现了个人路径或凭据前缀" % path.name)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
