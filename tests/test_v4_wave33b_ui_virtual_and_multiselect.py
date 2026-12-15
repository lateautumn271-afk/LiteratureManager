"""V4.3 Wave 33B — 文献库多选体验重写、零依赖虚拟滚动与侧栏 60fps 优化。

这一波钉住五个真实伤口，每一个都对应一条"以前真的会坏"的断言：

1. **「多选 / 全选本页」住在顶部命令条**。它们的作用域是**这一张表**，不是整页；
   放在命令条里，用户得先在顶上找开关再回表里看效果。搬进两张列表卡的
   `.card-head` 之后，控件与它控制的东西在同一个视觉组里。
2. **复选框上的 Shift+Click 连选失灵**。旧实现里 `<input type="checkbox">` 的
   `onClick` 只做了 `stopPropagation()`，直接点复选框会完全绕过带 `event.shiftKey`
   区间连选的 `handleWorkClick` / `handleFileClick`——只有点到 `<td>` 里复选框外侧
   的空白 padding 才连得起来。修复后两个入口共用同一套区间逻辑与同一个锚点。
3. **没有拖动划选**。3,000 行里要连选 200 行，只能 Shift 点两次再滚回去。
   橡皮筋划选把"按下 → 拖过"整段连续区间一次刷成目标状态；因为松手后浏览器仍会
   补一个 `click`，必须抑制一次冗余切换，否则起始行会被反选回去。
4. **`t("待下载队列（{queue.length} 条）")` 把占位符当字面量渲染**。`t()` 只认
   `{name}` 形式的具名参数，`{queue.length}` 里的点号不是合法参数名，于是界面上
   真的会显示"待下载队列（{queue.length} 条）"。
5. **大表全量重渲染 + 侧栏收放掉帧**。一张 3,000 行的表就是 24,000 个 `<td>`，
   勾一个复选框就要整表重排；`.nav` 动画期间每一帧都要重算 30px 毛玻璃。
   `VirtualRows` 把真实 DOM 压到二三十行，`.is-toggling` 在过渡的 220ms 里临时
   摘掉实时 `backdrop-filter`，静态观感 100% 还原。

全程只读文件，不联网、不启服务、不碰用户目录。
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
from tests.ui_source import read_page_source  # noqa: E402
UI = REPO / "ui" / "src"
PAGES = UI / "pages"
COMPONENTS = UI / "components"
STYLES = UI / "styles"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class Wave33BBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = read_page_source(PAGES / "LibraryPage.tsx")
        cls.acquire = read_page_source(PAGES / "AcquirePage.tsx")
        cls.discover = read_page_source(PAGES / "DiscoverPage.tsx")
        cls.app = _read(UI / "App.tsx")
        cls.en = _read(UI / "i18n" / "en.ts")
        cls.shell = _read(STYLES / "shell.css")
        cls.controls = _read(STYLES / "controls.css")


# --------------------------------------------------------------------------- #
# 1. 「多选 / 全选本页」搬进列表卡片头
# --------------------------------------------------------------------------- #


class MultiSelectPlacementTests(Wave33BBase):
    def test_controls_live_in_a_single_shared_jsx_block(self) -> None:
        self.assertIn("const multiSelectControls = (", self.library)
        block = self.library.split("const multiSelectControls = (", 1)[1].split("\n  );", 1)[0]
        for label in ("多选", "退出多选", "全选本页", "取消全选本页"):
            self.assertIn(f't("{label}")', block, label)

    def test_controls_are_rendered_exactly_twice_once_per_list_card(self) -> None:
        self.assertEqual(self.library.count("{multiSelectControls}"), 2)

    def test_both_usages_sit_inside_a_card_head(self) -> None:
        for match in re.finditer(r"\{multiSelectControls\}", self.library):
            window = self.library[max(0, match.start() - 420) : match.start()]
            self.assertIn('className="card-head"', window)

    def test_list_card_places_them_after_the_spacer(self) -> None:
        head = re.search(
            r'<span className="card-title">\{t\("文献"\)\}</span>.*?</div>\s*\n\s*\{batchBar\}',
            self.library,
            re.S,
        )
        self.assertIsNotNone(head)
        body = head.group(0)
        self.assertLess(body.index('className="spacer"'), body.index("{multiSelectControls}"))

    def test_directory_card_places_them_after_the_spacer(self) -> None:
        head = re.search(
            r'<span className="card-title">\{t\("目录"\)\}</span>.*?在资源管理器打开当前目录',
            self.library,
            re.S,
        )
        self.assertIsNotNone(head)
        body = head.group(0)
        self.assertLess(body.index('className="spacer"'), body.index("{multiSelectControls}"))

    def test_top_command_bar_no_longer_owns_the_labels(self) -> None:
        # 顶部命令条若还留着按钮，这些字面量就会出现第二次。
        self.assertEqual(self.library.count('t("多选")'), 1)
        self.assertEqual(self.library.count('t("退出多选")'), 1)
        self.assertEqual(self.library.count('t("全选本页")'), 2)
        self.assertEqual(self.library.count('t("取消全选本页")'), 2)

    def test_wave25_batch_contracts_still_hold(self) -> None:
        for token in (
            "handleWorkClick",
            "handleFileClick",
            "shiftKey",
            "ctrlKey",
            "metaKey",
            "className=\"row-check\"",
            'playSound("toggle")',
            "pickedWorks",
            "pickedFiles",
            "togglePageWorks",
            "togglePageFiles",
            "clearSelection",
            # V4.3-W34：Wave 33A 已把后端上限提到 2000，前端闸门跟着抬。
            "MAX_BATCH_FILES = 2000",
        ):
            self.assertIn(token, self.library, token)

    def test_no_batch_delete_entry_ever(self) -> None:
        for forbidden in ("批量删除", "删除所选", "batch_delete", "batch-delete",
                          "/api/library/files/delete", "api.remove("):
            self.assertNotIn(forbidden, self.library, forbidden)


# --------------------------------------------------------------------------- #
# 2. 复选框与行本体共用同一套 Shift 区间连选 + 拖动划选
# --------------------------------------------------------------------------- #


class CheckboxRangeAndBrushTests(Wave33BBase):
    def test_checkbox_click_handlers_exist(self) -> None:
        self.assertIn("const handleWorkCheckClick = useCallback(", self.library)
        self.assertIn("const handleFileCheckClick = useCallback(", self.library)

    def test_checkbox_handlers_read_shift_key(self) -> None:
        for name, range_fn, anchor in (
            ("handleWorkCheckClick", "selectWorkRange", "anchorWorkRef"),
            ("handleFileCheckClick", "selectFileRange", "anchorFileRef"),
        ):
            block = self.library.split(f"const {name} = useCallback(", 1)[1].split("\n  );", 1)[0]
            self.assertIn("event.shiftKey", block, name)
            self.assertIn(range_fn, block, name)
            self.assertIn(f"{anchor}.current", block, name)

    def test_checkbox_is_controlled_by_onclick_not_onchange(self) -> None:
        # 旧 bug 的形状：`onChange={() => toggleWork(item)}` + 只 stopPropagation 的 onClick。
        self.assertNotIn("onChange={() => toggleWork(item)}", self.library)
        self.assertNotIn("onChange={() => toggleFile(file)}", self.library)
        self.assertIn("onChange={() => {}}", self.library)

    def test_checkbox_keeps_keyboard_activation(self) -> None:
        self.assertEqual(self.library.count('event.key === " " || event.key === "Enter"'), 2)

    def test_row_body_click_maintains_the_anchor_in_multiselect(self) -> None:
        block = self.library.split("const handleWorkClick = useCallback(", 1)[1].split("\n  );", 1)[0]
        # 无条件维护锚点：点行本体之后 Shift 点复选框要有起点可连。
        self.assertRegex(block, r"anchorWorkRef\.current = item\.work_id;\s*\n\s*\},")

    def test_range_helpers_are_shared_by_both_entry_points(self) -> None:
        self.assertIn("const selectWorkRange = useCallback(", self.library)
        self.assertIn("const selectFileRange = useCallback(", self.library)
        self.assertIn("selectWorkRange(", self.library)
        self.assertIn("selectFileRange(", self.library)

    def test_brush_session_state_and_suppression_ref(self) -> None:
        self.assertIn("const brushRef = useRef<", self.library)
        self.assertIn("const suppressNextClickRef = useRef(false);", self.library)
        self.assertIn("const [brushKind, setBrushKind]", self.library)

    def test_brush_starts_only_from_the_checkbox_column_with_left_button(self) -> None:
        # 只有复选框列起手：在 DOI / 标题列按住拖动仍应能正常拖选复制文字。
        self.assertEqual(
            len(re.findall(r'className="c-check"\s+onPointerDown', self.library)), 2
        )
        self.assertEqual(
            self.library.count("if (event.button !== 0 || event.shiftKey) return;"), 2
        )
        self.assertIn('beginBrush("works"', self.library)
        self.assertIn('beginBrush("browse"', self.library)

    def test_brush_paints_a_continuous_range_not_just_the_hovered_row(self) -> None:
        block = self.library.split("const brushEnter = useCallback(", 1)[1].split("\n  );", 1)[0]
        self.assertIn("const [low, high] = from <= to ? [from, to] : [to, from];", block)
        self.assertIn("index >= low && index <= high", block)
        self.assertIn("session.targetChecked", block)

    def test_brush_container_class_and_window_cleanup(self) -> None:
        self.assertIn('" is-brush-selecting"', self.library)
        self.assertIn('window.addEventListener("pointerup", finish);', self.library)
        self.assertIn('window.addEventListener("pointercancel", abort);', self.library)
        self.assertIn('window.removeEventListener("pointerup", finish);', self.library)
        self.assertIn('window.removeEventListener("pointercancel", abort);', self.library)

    def test_redundant_click_after_a_drag_is_suppressed_once(self) -> None:
        self.assertIn("const consumeSuppressedClick = useCallback(", self.library)
        self.assertEqual(self.library.count("const consumeSuppressedClick = useCallback("), 1)
        # 只有真的拖动过才吞：纯单击必须保持丝滑。
        self.assertIn("if (session?.moved && !cancelled) {", self.library)
        self.assertIn("suppressNextClickRef.current = true;", self.library)
        # 拖到别的行松手时 click 落在 <tbody> 上，没人消费标志会吃掉下一次真实点击。
        self.assertIn('{ once: true },', self.library)
        # 每次新按下都清残留标志。
        self.assertIn("suppressNextClickRef.current = false;", self.library)
        # 三个入口都要先问一次。
        self.assertEqual(self.library.count("if (consumeSuppressedClick()) return;"), 4)

    def test_brush_sound_plays_once_per_gesture_not_per_row(self) -> None:
        block = self.library.split("const brushEnter = useCallback(", 1)[1].split("\n  );", 1)[0]
        self.assertIn("if (!session.moved) {", block)
        self.assertIn('playSound("toggle");', block)
        self.assertEqual(block.count('playSound("toggle");'), 1)


# --------------------------------------------------------------------------- #
# 3. `{queue.length}` 字面量插值 bug
# --------------------------------------------------------------------------- #


class QueueInterpolationTests(Wave33BBase):
    def test_acquire_uses_a_named_placeholder(self) -> None:
        self.assertIn('t("待下载队列（{n} 条）", { n: queue.length })', self.acquire)

    def test_literal_placeholder_is_gone_everywhere(self) -> None:
        for name, body in (
            ("AcquirePage.tsx", self.acquire),
            ("en.ts", self.en),
        ):
            self.assertNotIn("{queue.length}", body, name)

    def test_en_ts_carries_exactly_one_queue_title_key(self) -> None:
        keys = re.findall(r'"(待下载队列（[^"]*）)"\s*:', self.en)
        self.assertEqual(keys, ["待下载队列（{n} 条）"])
        self.assertIn('"待下载队列（{n} 条）": "Download queue ({n} items)"', self.en)

    def test_legacy_queue_contracts_still_hold(self) -> None:
        for token in (
            'data-testid="download-queue"',
            "待下载队列（",
            "queue.map(",
            "record.year",
            "onClick={() => onRemoveQueued(index)}",
            "queue-remove",
            "清空队列",
        ):
            self.assertIn(token, self.acquire, token)


# --------------------------------------------------------------------------- #
# 4. 零依赖虚拟滚动组件与两处接入
# --------------------------------------------------------------------------- #


class VirtualRowsTests(Wave33BBase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.virtual = _read(COMPONENTS / "VirtualRows.tsx")

    def test_component_exists_and_is_default_exported(self) -> None:
        self.assertTrue((COMPONENTS / "VirtualRows.tsx").exists())
        self.assertIn("export default function VirtualRows<T>(", self.virtual)
        self.assertIn("export interface VirtualRowsProps<T> {", self.virtual)

    def test_zero_third_party_dependencies(self) -> None:
        sources = set(re.findall(r'from\s+"([^"]+)"', self.virtual))
        self.assertEqual(sources, {"react"})

    def test_props_signature(self) -> None:
        block = self.virtual.split("export interface VirtualRowsProps<T> {", 1)[1].split("\n}", 1)[0]
        for prop in (
            "items: readonly T[];",
            "scrollContainerRef: RefObject<HTMLElement | null>;",
            "rowHeight?: number;",
            "overscan?: number;",
            "threshold?: number;",
            "colSpan: number;",
            "expandedIndex?: number | null;",
            "expandedHeight?: number;",
            "renderRow: (item: T, index: number) => ReactNode;",
        ):
            self.assertIn(prop, block, prop)

    def test_defaults_match_the_design(self) -> None:
        for default in ("rowHeight = 36", "overscan = 10", "threshold = 80"):
            self.assertIn(default, self.virtual, default)

    def test_windowing_keeps_native_table_semantics(self) -> None:
        self.assertIn('className="virtual-spacer"', self.virtual)
        self.assertIn('aria-hidden="true"', self.virtual)
        self.assertIn("colSpan={colSpan}", self.virtual)
        # 高度为 0 的占位行不渲染，否则会多出一条空行。
        self.assertIn("{topHeight > 0 ? (", self.virtual)
        self.assertIn("{bottomHeight > 0 ? (", self.virtual)

    def test_scroll_listener_is_passive_and_raf_coalesced(self) -> None:
        self.assertIn('addEventListener("scroll", schedule, { passive: true })', self.virtual)
        self.assertIn("window.requestAnimationFrame", self.virtual)
        self.assertIn("window.cancelAnimationFrame", self.virtual)
        self.assertIn("new ResizeObserver", self.virtual)

    def test_never_renders_blank_when_the_viewport_is_unmeasurable(self) -> None:
        self.assertIn("const FALLBACK_VIEWPORT = 480;", self.virtual)
        self.assertIn("node.clientHeight > 0 ? node.clientHeight : FALLBACK_VIEWPORT", self.virtual)

    def test_small_tables_bypass_windowing_entirely(self) -> None:
        self.assertIn("const virtualized = count >= threshold;", self.virtual)
        self.assertIn("if (!virtualized) {", self.virtual)

    def test_acquire_queue_is_memoised_and_virtualised(self) -> None:
        self.assertIn('import VirtualRows from "../components/VirtualRows";', self.acquire)
        self.assertIn("const QueuePreviewCard = memo(function QueuePreviewCard({", self.acquire)
        self.assertIn("<QueuePreviewCard", self.acquire)
        # `queue` 数组每次渲染都是新引用，必须在 memo 组件内部再 derive 一次。
        self.assertIn("() => queue.map((record, index) => ({ record, index }))", self.acquire)
        self.assertIn("<VirtualRows", self.acquire)

    def test_acquire_queue_wrap_has_a_definite_height_and_scrolls(self) -> None:
        pages = _read(STYLES / "pages.css")
        block = pages.split(".queue-preview .table-wrap {", 1)[1].split("}", 1)[0]
        self.assertIn("max-height:", block)
        self.assertIn("overflow: auto", block)

    def test_discover_result_table_is_memoised_and_virtualised(self) -> None:
        self.assertIn('import VirtualRows from "../components/VirtualRows";', self.discover)
        self.assertIn("const ResultRow = memo(function ResultRow({", self.discover)
        self.assertIn("<VirtualRows", self.discover)
        self.assertIn("scrollContainerRef={resultWrapRef}", self.discover)
        self.assertIn("expandedIndex={openRowPosition}", self.discover)
        self.assertIn("expandedHeight={REVIEW_ROW_HEIGHT}", self.discover)
        self.assertIn("const REVIEW_ROW_HEIGHT = 320;", self.discover)

    def test_discover_row_callbacks_are_referentially_stable(self) -> None:
        # 每次渲染新建的回调会让 `memo` 等于没写。
        self.assertIn("const rowActionsRef = useRef<RowActions | null>(null);", self.discover)
        self.assertIn("const rowActions = useMemo<RowActions>(", self.discover)
        self.assertIn("}, []);", self.discover)
        self.assertIn("const reviewState = useMemo<RowReviewState>(", self.discover)

    def test_discover_table_wrap_is_the_scroll_container(self) -> None:
        self.assertIn('<div className="table-wrap" ref={resultWrapRef}>', self.discover)


# --------------------------------------------------------------------------- #
# 5. 侧栏收放 60fps 优化与样式表天花板
# --------------------------------------------------------------------------- #


class SidebarPerfAndCssTests(Wave33BBase):
    def test_nav_is_layout_isolated_without_paint_containment(self) -> None:
        block = self.shell.split("\n.nav {", 1)[1].split("\n}", 1)[0]
        self.assertIn("contain: layout style;", block)
        # paint 隔离会把溢出导航栏的弹层裁掉。
        self.assertNotIn("contain: paint", block)

    def test_nav_dropping_blur_only_while_toggling(self) -> None:
        self.assertIn(".nav.is-toggling {", self.shell)
        block = self.shell.split(".nav.is-toggling {", 1)[1].split("}", 1)[0]
        self.assertIn("backdrop-filter: none;", block)
        self.assertIn("-webkit-backdrop-filter: none;", block)
        self.assertIn("will-change: width;", block)

    def test_content_is_layout_isolated(self) -> None:
        block = self.shell.split("\n.content {", 1)[1].split("\n}", 1)[0]
        self.assertIn("contain: layout style;", block)

    def test_app_mounts_the_transient_class_for_220ms(self) -> None:
        self.assertIn("const [navToggling, setNavToggling] = useState(false);", self.app)
        self.assertIn('" is-toggling"', self.app)
        self.assertIn("window.setTimeout(() => setNavToggling(false), 220);", self.app)
        self.assertIn("}, [collapsed]);", self.app)

    def test_reduced_motion_has_both_branches_for_nav(self) -> None:
        media = self.shell.split("@media (prefers-reduced-motion: reduce) {")[-1]
        self.assertIn(".nav {", media)
        self.assertIn("transition: none;", media)
        self.assertIn(':root[data-motion="reduced"] .nav {', self.shell)
        self.assertIn(':root[data-motion="reduced"] .nav.is-toggling {', self.shell)

    def test_table_wrap_is_layout_isolated(self) -> None:
        self.assertRegex(self.controls, r"\.table-wrap \{\s*\n\s*contain: layout style;\s*\n\}")

    def test_brush_selecting_disables_text_selection(self) -> None:
        self.assertIn(".table-wrap.is-brush-selecting", self.controls)
        block = self.controls.split(".table-wrap.is-brush-selecting", 1)[1].split("}", 1)[0]
        self.assertIn("user-select: none;", block)
        self.assertIn("-webkit-user-select: none;", block)
        # `.table` 自己写着 `user-select: text`，必须一起压掉。
        self.assertIn(".table-wrap.is-brush-selecting .table", self.controls)

    def test_virtual_spacer_rows_carry_no_box_decoration(self) -> None:
        self.assertIn("tr.virtual-spacer > td {", self.controls)
        block = self.controls.split("tr.virtual-spacer > td {", 1)[1].split("}", 1)[0]
        self.assertIn("padding: 0 !important;", block)
        self.assertIn("border: 0 !important;", block)
        self.assertIn("height: 0 !important;", block)
        self.assertIn("tr.virtual-spacer:hover > td {", self.controls)

    def test_every_stylesheet_stays_under_the_ceiling(self) -> None:
        for path in sorted(STYLES.glob("*.css")):
            lines = len(_read(path).splitlines())
            self.assertLess(lines, 700, f"{path.name} = {lines}")
            if path.name == "fluent.css":
                self.assertLess(lines, 500, f"{path.name} = {lines}")

    def test_new_rules_did_not_pile_into_the_near_full_tables(self) -> None:
        for name, ceiling in (
            ("library.css", 700),
            ("workspace.css", 700),
            ("pipeline.css", 700),
            ("fluent.css", 500),
        ):
            lines = len(_read(STYLES / name).splitlines())
            self.assertLess(lines, ceiling, f"{name} = {lines}")


if __name__ == "__main__":
    unittest.main()
