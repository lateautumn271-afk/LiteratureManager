"""V4.0 Wave 27（Phase 2）— 四页极简壳、隐私卫生与 4.0.0 发布波次。

Wave 26（Phase 1）把「发现与导入」改成了单行命令条 + 弹层 + 折叠条，但另外三页
仍然顶着 `<h2 className="page-title">`、一摞彩色徽章、一排平铺按钮。这一波把同一
套披露预算（`docs/UI_DESIGN_SYSTEM.md` §2）推广到全部四页，并把版本推到 4.0.0。

三块，各自钉住一个真实伤口：

1. **文献库**。原来页头一行标题 + 3 个徽章、工具条 9 个平铺按钮（其中 6 个一年点
   几次），维护卡常年占着列表右侧的半屏。现在：一句 `.stat-inline`、一个
   「管理 ▾」弹层、一条默认收起的「库维护」。但 Wave 25 的多选/批量能力**一个都
   没少**——`pickedWorks` 的跨页 `Map`、`全选本页`、四个批量动作、零批量删除。

2. **下载与补齐**。Stage-2 原来是 7 个各有底色的统计方块，第一眼看到的是"颜色"
   而不是"还剩几篇"；Stage-3 的 9 个按钮 + 1 个复选框在窄屏要换三行。现在统计是
   一行安静的数字，低频动作进「更多工具 ▾」，而 Wave 25 的移除/清空（含两步确认）
   全部保留。

3. **待核实与报告**。6 个筛选药丸 + 4 个导出按钮 + 打开目录 + 刷新，共 12 个同权重
   控件。现在两段：状态 `.seg-control`，动作「导出 ▾」，剩下两个图标。

另外两条：`4.0.0` 要在 Python 包、`pyproject.toml`、`ui/package.json` 三处一致；
每张样式表仍严格少于 700 行。

全程只读文件，不联网、不启服务、不碰用户目录。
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

CSS_CEILING = 700


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_jsx_comments(text: str) -> str:
    """去掉 JSX 注释：解释"我们把 X 搬走了"的注释是证据，不是违规。"""
    return re.sub(r"\{?/\*.*?\*/\}?", "", text, flags=re.S)


# --------------------------------------------------------------------------- #
# 1. 文献库：极简单行命令条 + 折叠维护
# --------------------------------------------------------------------------- #


class LibraryPageMinimalismTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = read_page_source(PAGES / "LibraryPage.tsx")
        cls.body = _strip_jsx_comments(cls.raw)

    def test_it_no_longer_writes_its_own_title_or_badge_stack(self):
        self.assertNotIn('className="page-title"', self.body)
        self.assertNotIn("page-head", self.body,
                         "页头整块应该消失：标题归顶栏，统计归 .stat-inline")
        # 三个不同底色的方块换成一串「3 库 · 242 文献」。
        self.assertIn('className="stat-inline"', self.body)
        self.assertIn('<b>{libraries.length}</b>', self.body)

    def test_the_grid_bar_is_hidden_so_the_page_owns_the_layout_entry(self):
        self.assertIn("hideBar", self.body)
        self.assertIn("ref={gridRef}", self.body)
        self.assertIn("useRef<GridHandle>(null)", self.body)
        self.assertIn("onPresetChange={setGridPreset}", self.body)
        # 预设仍然只有一个实现路径：网格的 choosePreset。
        self.assertIn("gridRef.current?.choosePreset(preset.id)", self.body)

    def test_the_manage_popover_groups_every_low_frequency_action(self):
        self.assertIn("import PopoverMenu", self.raw)
        self.assertIn("<PopoverMenu", self.body)
        self.assertIn('label={t("管理")}', self.body)
        # 六个低频动作一个都不能少——收起不等于删除。
        for label in ("登记库", "扫描入库", "打开目录", "导入到 Zotero",
                      "删除库（取消登记）"):
            with self.subTest(label=label):
                self.assertIn('label: t("%s")' % label, self.body)
        # 破坏性动作单独标红，并仍然走二次确认。
        self.assertIn("danger: true", self.body)
        self.assertIn("setRemoveOpen(true)", self.body)

    def test_the_three_layout_presets_left_the_manage_popover_for_the_topbar(self):
        """Wave 28 把布局预设从「管理 ▾」搬进顶栏那个四页共用的「⊞ 布局」。

        这条断言的**目标**变了，但守的东西没变：布局入口必须仍然只有一个、仍然走
        网格自己的 `choosePreset`。原先"预设住在管理弹层里"是实现细节——而正是这个
        细节让用户以为另外两页的布局按钮被删了（一个入口要在两个不同弹层里找，就
        等于不存在）。所以这里改成断言"页面把预设登记给顶栏，且不再自己画入口"。
        """
        self.assertIn("useLayoutSlot({", self.body)
        self.assertIn('page: "library"', self.body)
        self.assertIn("gridRef.current?.choosePreset(preset.id)", self.body)
        # 布局预设不再混在「管理 ▾」里。
        self.assertNotIn("layout-${preset.id}", self.body)
        self.assertNotIn("sep-layout", self.body)

    def test_the_maintenance_card_is_a_collapsed_bar(self):
        self.assertIn("import CollapsibleBar", self.raw)
        self.assertIn("<CollapsibleBar", self.body)
        self.assertIn('title={t("库维护")}', self.body)
        self.assertIn("defaultOpen={false}", self.body)
        # 有计划或在审批时必须自动展开：生成完计划却看不见是退步。
        self.assertIn("open={maintenanceOpen || Boolean(plan) || applyOpen}", self.body)
        # 收起时也要看得见现状。
        self.assertIn("生成计划只读，不改动文件", self.body)

    def test_the_single_row_bar_keeps_the_high_frequency_controls(self):
        for needle in ('className="cmd-bar"', 'className="seg-control"',
                       "选择库", "DOI / 标题 / 作者", "多选", "刷新"):
            with self.subTest(needle=needle):
                self.assertIn(needle, self.body)


class LibraryBatchContractStillHolds(unittest.TestCase):
    """Wave 25 的能力是"已经交付过"的，不该被一次外观重构带走。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.body = read_page_source(PAGES / "LibraryPage.tsx")

    def test_dual_mode_selection_survives(self):
        self.assertIn("ctrlKey", self.body)
        self.assertIn("shiftKey", self.body)
        self.assertIn("handleWorkClick", self.body)
        self.assertIn("handleFileClick", self.body)
        self.assertIn("multiSelect", self.body)
        self.assertIn('className="row-check"', self.body)

    def test_cross_page_selection_map_survives(self):
        self.assertIn("Map<number, SelectedWork>", self.body)
        self.assertIn("setPickedWorks(new Map())", self.body)
        self.assertIn("clearSelection", self.body)

    def test_all_four_batch_actions_and_the_page_selector_survive(self):
        self.assertIn("全选本页", self.body)
        self.assertIn("取消全选本页", self.body)
        self.assertIn("退出多选", self.body)
        self.assertIn("批量复制路径", self.body)
        self.assertIn("送去「发现与导入」批量解析", self.body)
        self.assertIn("批量复制 DOI", self.body)
        self.assertIn("批量导入到 Zotero", self.body)
        self.assertIn("selectedCount >= 2", self.body)
        self.assertIn("multiSelect && selectedCount >= 1", self.body)

    def test_no_batch_disk_delete_surface_appeared(self):
        for forbidden in ("批量删除", "删除所选", "batch_delete", "batch-delete",
                          "/api/library/files/delete"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.body)
        # 唯一带删除字样的动作仍然是"取消登记"。
        self.assertIn("删除库（取消登记）", self.body)


# --------------------------------------------------------------------------- #
# 2. 下载与补齐：去拥挤的 Stage-2 / 收敛的 Stage-3
# --------------------------------------------------------------------------- #


class AcquirePageMinimalismTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = read_page_source(PAGES / "AcquirePage.tsx")
        cls.body = _strip_jsx_comments(cls.raw)

    def test_it_no_longer_writes_its_own_title(self):
        self.assertNotIn('className="page-title"', self.body)
        self.assertNotIn("page-head", self.body)

    def test_the_seven_stat_pills_became_one_quiet_line(self):
        # 七个方块（.counts / .count / .count-n）整体退场。
        self.assertNotIn('className="counts"', self.body)
        self.assertNotIn("count-n", self.body)
        self.assertIn('className="cmd-bar counts-inline"', self.body)
        self.assertIn('className="stat-inline is-dotted"', self.body)
        # 语义点只给"进去了 / 卡住了 / 没了"三种。
        self.assertIn("const COUNT_TONE", self.raw)
        self.assertIn('need_approval: "warn"', self.body)
        self.assertIn('failed: "err"', self.body)

    def test_the_secondary_stage3_tools_moved_into_one_popover(self):
        self.assertIn("import PopoverMenu", self.raw)
        self.assertIn('label={t("更多工具")}', self.body)
        self.assertIn("trigger={<><Wrench size={13} /> {t(\"更多工具\")}</>}", self.body)
        for label in ("启动 Chrome", "置顶 Chrome", "导出清单", "继续补齐",
                      "允许单页", "清空未完成"):
            with self.subTest(label=label):
                self.assertIn(label, self.body)

    def test_the_primary_stage3_actions_stay_on_the_bar(self):
        self.assertIn('className="cmd-bar"', self.body)
        self.assertIn("一键校园网补齐", self.body)
        self.assertIn("批量校验归档", self.body)
        self.assertIn('t("移除已选 ({n})", { n: selectedVisible.length })', self.body)

    def test_the_grid_bar_is_hidden_and_presets_are_in_the_popover(self):
        self.assertIn("hideBar", self.body)
        self.assertIn("ref={gridRef}", self.body)
        self.assertIn("gridRef.current?.choosePreset(preset.id)", self.body)


class AcquireDismissContractStillHolds(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.body = read_page_source(PAGES / "AcquirePage.tsx")

    def test_row_checkboxes_and_the_header_select_all_survive(self):
        self.assertIn('className="row-check"', self.body)
        self.assertIn("indeterminate", self.body)
        self.assertIn("toggleDismissAll", self.body)
        self.assertIn("selectableIds", self.body)

    def test_row_action_and_context_menu_survive(self):
        self.assertIn("从待补齐列表移除", self.body)
        self.assertIn("unresolvedMenu", self.body)
        self.assertIn("<ContextMenu", self.body)

    def test_the_two_step_clear_is_still_two_steps(self):
        self.assertIn("清空未完成", self.body)
        self.assertIn("确认清空", self.body)
        self.assertIn("confirmClear", self.body)
        self.assertIn("确认放弃全部 {n} 条未完成？", self.body)
        # 打包后的 WebView 里 window.confirm 会阻塞渲染线程。
        self.assertNotIn("window.confirm(", self.body)

    def test_counts_come_back_from_the_response(self):
        self.assertIn("payload.unresolved_count", self.body)
        self.assertIn("payload.skipped_rows", self.body)
        self.assertIn("已放弃", self.body)

    def test_the_queue_preview_is_untouched(self):
        self.assertIn("待下载队列（", self.body)
        self.assertIn("download-queue", self.body)
        self.assertIn("清空队列", self.body)
        self.assertIn("queue.map(", self.body)
        self.assertIn('queue.length ? " accent" : ""', self.body)


# --------------------------------------------------------------------------- #
# 3. 待核实与报告：导出收进一个弹层
# --------------------------------------------------------------------------- #


class ReviewReportsMinimalismTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = _read(PAGES / "ReviewReportsPage.tsx")
        cls.body = _strip_jsx_comments(cls.raw)

    def test_it_no_longer_writes_its_own_title(self):
        self.assertNotIn('className="page-title"', self.body)
        self.assertNotIn("page-head", self.body)

    def test_the_filters_are_a_borderless_segment_control(self):
        self.assertIn('className="seg-control"', self.body)
        self.assertNotIn('className="chips"', self.body)
        self.assertIn('role="tab"', self.body)
        self.assertIn("aria-selected={filter === item.id}", self.body)

    def test_one_export_popover_unifies_all_four_formats(self):
        self.assertIn("import PopoverMenu", self.raw)
        self.assertIn('label={t("导出")}', self.body)
        self.assertIn("const exportItems: PopoverEntry[] = EXPORTS.map", self.body)
        for fmt in ('format: "csv"', 'format: "json"',
                    'label: "DOI 清单"', 'label: "未完成清单"'):
            with self.subTest(fmt=fmt):
                self.assertIn(fmt, self.body)
        # 原来四个各占一个按钮的 `<Download size={12} /> {t(item.label)}` 已消失。
        self.assertNotIn("<Download size={12} /> {t(item.label)}", self.body)

    def test_a_quiet_refresh_remains_and_the_layout_entry_moved_to_the_topbar(self):
        """Wave 28：布局入口搬进顶栏（与另外三页同一个位置），本页只留刷新与目录。

        原断言守的是"命令条里还有一个安静的布局触发器"。搬到顶栏之后这一条不再成立
        ——四页共用一个按钮才是这一波真正要的东西，所以断言改成"本页登记预设、且
        自己不再画布局触发器"。
        """
        self.assertIn("useLayoutSlot({", self.body)
        self.assertIn('page: "review"', self.body)
        self.assertIn("gridRef.current?.choosePreset(preset.id)", self.body)
        self.assertNotIn('label={t("布局")}', self.body)
        self.assertIn('className="cmd-trigger"', self.body)
        self.assertIn('title={t("刷新")}', self.body)

    def test_the_raw_status_filters_moved_into_one_popover(self):
        """六个状态平铺会把工具条撑爆，统计行被裁成「… 当前 阶」。"""
        self.assertIn("const PRIMARY_FILTERS", self.body)
        self.assertIn("const DETAIL_FILTERS", self.body)
        self.assertIn('label={t("筛选")}', self.body)
        self.assertIn("detailFilterActive", self.body)
        # 三个日常口径留在分段器里；三个原始状态码收进弹层。
        for label in ("需关注", "全部", "失败"):
            with self.subTest(label=label):
                self.assertIn('label: "%s"' % label, self.body)
        for state in ("NEED_REVIEW", "NEED_APPROVAL", "SUCCESS"):
            with self.subTest(state=state):
                self.assertIn('id: "%s"' % state, self.body)

    def test_the_scope_note_stopped_owning_a_row(self):
        # 那句话还在，但已经缩进命令条的 title 里，不再独占一行。
        self.assertIn("阶段一的引文核对在「发现与导入」里确认", self.body)
        self.assertNotIn('className="stage-note"', self.body)

    def test_it_still_reuses_the_existing_counts(self):
        self.assertIn("counts.by_state", self.body)
        self.assertIn("counts.by_stage", self.body)
        self.assertNotIn("/api/review/summary", self.body)


# --------------------------------------------------------------------------- #
# 4. 音效：只挂在有意义的位置
# --------------------------------------------------------------------------- #


class SoundWiringTests(unittest.TestCase):
    def test_library_wires_toggle_tap_success_warn(self):
        body = read_page_source(PAGES / "LibraryPage.tsx")
        self.assertIn("import { playSound }", body)
        self.assertIn('playSound("toggle")', body)   # 多选/勾选/全选本页
        self.assertIn('playSound("tap")', body)      # 切视图/批量复制/送去解析
        self.assertIn('playSound("success")', body)  # 扫描完成/导出/直推
        self.assertIn('playSound("warn")', body)     # 失败分支
        # 悬停与键盘输入永远静音。
        self.assertNotRegex(body, r"onMouseEnter[^\n]*playSound")
        self.assertNotRegex(body, r"onKeyDown[^\n]*playSound")

    def test_acquire_wires_tap_toggle_success_warn(self):
        body = read_page_source(PAGES / "AcquirePage.tsx")
        self.assertIn("import { playSound }", body)
        for kind in ("tap", "toggle", "success", "warn"):
            with self.subTest(kind=kind):
                self.assertIn('playSound("%s")' % kind, body)
        self.assertNotRegex(body, r"onMouseEnter[^\n]*playSound")
        self.assertNotRegex(body, r"onKeyDown[^\n]*playSound")

    def test_reports_wires_tap_success_warn(self):
        body = _read(PAGES / "ReviewReportsPage.tsx")
        self.assertIn("import { playSound }", body)
        for kind in ("tap", "success", "warn"):
            with self.subTest(kind=kind):
                self.assertIn('playSound("%s")' % kind, body)

    def test_no_page_plays_a_sound_on_hover_or_typing(self):
        for name in ("LibraryPage", "AcquirePage", "ReviewReportsPage"):
            body = read_page_source(PAGES / ("%s.tsx" % name))
            with self.subTest(page=name):
                self.assertNotRegex(body, r"onMouseEnter[^\n]*playSound")
                self.assertNotRegex(body, r"onKeyDown[^\n]*playSound")


# --------------------------------------------------------------------------- #
# 5. 4.0.0 版本一致性与 CSS 天花板
# --------------------------------------------------------------------------- #


class ReleaseParityTests(unittest.TestCase):
    def test_the_python_package_reports_four_zero_zero(self):
        import litman  # noqa: PLC0415

        self.assertEqual(litman.__version__, "4.5.0")

    def test_pyproject_agrees_and_says_v4(self):
        data = tomllib.loads(_read(REPO / "pyproject.toml"))
        self.assertEqual(data["project"]["version"], "4.5.0")
        self.assertIn("v4.0", data["project"]["description"])

    def test_the_ui_package_agrees(self):
        data = json.loads(_read(REPO / "ui" / "package.json"))
        self.assertEqual(data["version"], "4.5.0")

    def test_the_skill_header_follows_the_release(self):
        header = _read(REPO / "skills" / "reference-adjudication" / "SKILL.md").split("---", 2)[1]
        self.assertIn("version: 4.5.0", header)

    def test_no_source_file_still_claims_three_six(self):
        for name in ("src/litman/__init__.py", "pyproject.toml", "ui/package.json"):
            with self.subTest(name=name):
                self.assertNotIn("3.6.0", _read(REPO / name))


class CssCeilingTests(unittest.TestCase):
    def test_every_stylesheet_stays_under_seven_hundred_lines(self):
        sheets = sorted(STYLES.glob("*.css"))
        self.assertGreater(len(sheets), 10)
        over = {p.name: len(_read(p).splitlines()) for p in sheets
                if len(_read(p).splitlines()) >= CSS_CEILING}
        self.assertEqual(over, {}, "这些样式表超过 %d 行了：%s" % (CSS_CEILING, over))

    def test_the_wave27_stat_row_styles_live_in_controls(self):
        controls = _read(STYLES / "controls.css")
        self.assertIn(".stat-inline.is-dotted", controls)
        self.assertIn(".counts-inline", controls)
        # library.css 只剩不到 5 行余量：一个字节都不该再往里塞。
        library = _read(STYLES / "library.css")
        self.assertLess(len(library.splitlines()), CSS_CEILING)
        self.assertNotIn(".counts-inline", library)


if __name__ == "__main__":
    unittest.main()
