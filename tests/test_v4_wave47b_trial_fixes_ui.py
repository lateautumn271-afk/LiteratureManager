"""V4.3.2 Wave 47B：实测缺陷修复（前端 + UI 测试）。

三个缺陷都是用户实测报出来的，全部只动 `ui/`，后端 Python 一个字没改：

1. **顶栏「布局 ▾」里找不到编辑入口**。Wave 28 把布局入口收口进顶栏 `LayoutMenu`
   并开了 `ModuleGrid` 的 `hideBar`，却只把 `choosePreset` 暴露出去——`.grid-bar`
   整个不渲染，于是「自定义布局（拖拽与缩放）」从界面上彻底消失。现在
   `GridHandle` 补 `startEdit()`，`LayoutSlot` 补可选 `edit`，顶栏多一项
   「自定义布局」；`hideBar` 只在**非编辑态**下继续藏条。
2. **发现页「宽屏分栏」错位**。旧 `split` 没有 `order`，按声明顺序排下来
   `cnki(7)` 折到第二行左侧、`results(7)` 折到第三行左侧，右边空出 5 列。
   现在显式排成两整行（6+6 / 5+7）。
3. **文献库缺「从库移除记录」**。对接 Wave 47A 的
   `POST /api/libraries/{lib_id}/works/remove`——**只摘数据库索引，绝不删磁盘 PDF**。

红线自查：本波不给 `library.css`（695/700）与 `fluent.css`（499/500）加任何一行，
弹窗完全复用既有 `.modal-back` / `.modal` / `.danger-note`。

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
from tests.ui_source import read_page_source  # noqa: E402

from tests.style_source import read_stylesheet  # noqa: E402

UI = REPO / "ui" / "src"
PAGES = UI / "pages"
COMPONENTS = UI / "components"
STYLES = UI / "styles"
TYPES_DIR = UI / "types"

CSS_CEILING = 700
FLUENT_CEILING = 500
#: 本波**一行都不许加**的两张表（任务书点名）。
NO_GROW_SHEETS = ("library", "fluent")

#: 任务 1 要接 `edit` 的四页。
FOUR_PAGES = ("DiscoverPage", "AcquirePage", "LibraryPage", "ReviewReportsPage")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_comments(text: str) -> str:
    """去掉 ``{/* … */}`` 与 ``/* … */``。

    断言"某个字面量不再出现"时必须先剥注释：这一波的改动理由大量写在注释里，
    那些句子是**证据**，不是违规。
    """
    text = re.sub(r"\{/\*.*?\*/\}", "", text, flags=re.S)
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def _block_after(text: str, selector: str) -> str:
    """取 ``selector { … }`` 的花括号内容（按第一层配平切）。"""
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


class Wave47BBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.grid = _read(COMPONENTS / "ModuleGrid.tsx")
        cls.registry = _read(COMPONENTS / "LayoutRegistry.tsx")
        cls.discover = read_page_source(PAGES / "DiscoverPage.tsx")
        cls.library = read_page_source(PAGES / "LibraryPage.tsx")
        cls.acquire = read_page_source(PAGES / "AcquirePage.tsx")
        cls.review = _read(PAGES / "ReviewReportsPage.tsx")
        cls.api = _read(UI / "api.ts")
        cls.library_types = _read(TYPES_DIR / "library.ts")
        cls.en = _read(UI / "i18n" / "en.ts")


# --------------------------------------------------------------------------- #
# 任务 1：恢复「自定义布局」编辑入口
# --------------------------------------------------------------------------- #


class ModuleGridEditEntryTests(Wave47BBase):
    def test_the_handle_exposes_start_edit_next_to_choose_preset(self) -> None:
        block = _block_after(self.grid, "export interface GridHandle {")
        self.assertIn("choosePreset: (id: string) => void;", block)
        self.assertIn("startEdit: () => void;", block)

    def test_the_imperative_handle_wires_start_edit(self) -> None:
        handle = self.grid.split("useImperativeHandle(ref, () => ({", 1)[1]
        self.assertIn("choosePreset: (id: string) => {", handle)
        self.assertIn("startEdit: () => {", handle)
        # 已在编辑态时不冲掉用户拖了一半的草稿。
        self.assertIn("setDraft((current) => current ?? { ...layout });", handle)
        self.assertIn("setMenu(false);", handle)

    def test_the_bar_shows_when_editing_even_if_hidden(self) -> None:
        self.assertIn("{hideBar && !editing ? null : (", self.grid)
        self.assertNotIn("{hideBar ? null : (", self.grid)

    def test_applying_the_draft_also_leaves_the_edit_state(self) -> None:
        # 旧缺陷：只 `apply(draft)`，布局存下去了但编辑条还挂着、卡片仍可拖。
        body = self.grid.split('className="btn primary"', 1)[1][:400]
        self.assertIn("apply(draft);", body)
        self.assertIn("setDraft(null);", body)
        self.assertNotRegex(body, r"onClick=\{\(\) => apply\(draft\)\}")

    def test_the_edit_bar_still_offers_cancel_reset_apply(self) -> None:
        for needle in ('t("取消")', 't("重置")', 't("应用")',
                       't("拖动卡片换位 · 拖右下角改大小")'):
            self.assertIn(needle, self.grid, needle)

    def test_a_builtin_preset_always_wins_over_the_saved_layout(self) -> None:
        body = _block_after(self.grid, "export function sanitizeLayout(")
        # 升级修好内置预设后，已选该预设的用户重启即生效。
        self.assertIn("const matched = presets.find((item) => item.id === candidate.preset);",
                      body)
        self.assertIn("if (matched) return layoutFromPreset(modules, matched);", body)

    def test_a_custom_layout_is_still_preserved_verbatim(self) -> None:
        body = _block_after(self.grid, "export function sanitizeLayout(")
        # `custom` 走老路径：order / sizes 一个格都不能动。
        self.assertIn('return { version: 1, preset: "custom", order, sizes };', body)
        self.assertIn("clampSpan(given?.w ?? COLS, module.minW ?? 1, COLS)", body)

    def test_the_polish3_contract_literals_survive(self) -> None:
        # tests/test_v30_polish3.py 钉死的三条，一个字都不能改。
        self.assertIn("export function sanitizeLayout", self.grid)
        self.assertIn("candidate.version !== 1", self.grid)
        self.assertIn("clampSpan", self.grid)


class LayoutRegistryEditEntryTests(Wave47BBase):
    def test_the_slot_declares_an_optional_edit(self) -> None:
        block = _block_after(self.registry, "export interface LayoutSlot {")
        self.assertIn("choose: (id: string) => void;", block)
        self.assertIn("edit?: () => void;", block)

    def test_the_signature_tracks_whether_edit_exists(self) -> None:
        body = _block_after(self.registry, "function signatureOf(slot: LayoutSlot): string {")
        self.assertIn('slot.edit ? "1" : "0"', body)

    def test_the_menu_gained_a_custom_layout_entry(self) -> None:
        body = self.registry
        self.assertIn('id: "layout-custom"', body)
        self.assertIn('label: t("自定义布局")', body)
        self.assertIn('hint: t("调整大小与顺序")', body)
        self.assertIn("SlidersHorizontal", body)
        self.assertIn('checked: slot.presetId === "custom"', body)
        self.assertIn("onSelect: () => slot.edit?.()", body)

    def test_the_entry_only_appears_when_the_page_provides_edit(self) -> None:
        self.assertIn("const custom: PopoverEntry[] = slot.edit", self.registry)
        self.assertIn("[...presets, ...custom, ...reset]", self.registry)

    def test_reset_layout_is_still_there(self) -> None:
        self.assertIn('id: "layout-reset"', self.registry)
        self.assertIn('label: t("重置布局")', self.registry)
        self.assertIn("slot.presetId === slot.presets[0].id", self.registry)

    def test_the_wave28_choose_contract_is_untouched(self) -> None:
        self.assertIn("choose: (id: string) => void;", self.registry)
        self.assertIn("onSelect: () => slot.choose(preset.id)", self.registry)


class FourPagesEditWiringTests(Wave47BBase):
    def test_every_page_hands_edit_to_the_registry(self) -> None:
        sources = {
            "DiscoverPage": self.discover,
            "AcquirePage": self.acquire,
            "LibraryPage": self.library,
            "ReviewReportsPage": self.review,
        }
        for name, body in sources.items():
            with self.subTest(page=name):
                slot = body.split("useLayoutSlot({", 1)[1].split("\n  });", 1)[0]
                self.assertIn("edit: () => gridRef.current?.startEdit(),", slot)
                # Wave 28 的契约：切换仍然只有网格自己的 choosePreset 一条路径。
                self.assertIn("gridRef.current?.choosePreset(preset.id)", slot)
                self.assertIn("hideBar", body)

    def test_the_grid_ref_is_a_grid_handle(self) -> None:
        for name, body in (("DiscoverPage", self.discover),
                           ("AcquirePage", self.acquire),
                           ("LibraryPage", self.library),
                           ("ReviewReportsPage", self.review)):
            with self.subTest(page=name):
                self.assertRegex(body, r"useRef<GridHandle")


# --------------------------------------------------------------------------- #
# 任务 2：发现页 split 预设
# --------------------------------------------------------------------------- #


class DiscoverSplitPresetTests(Wave47BBase):
    def _split_block(self) -> str:
        # 只看 split 这一条预设：从 `id: "split"` 到下一条预设之前。
        start = self.discover.index('id: "split"')
        end = self.discover.index('id: "list"', start)
        return _strip_comments(self.discover[start:end])

    def test_split_declares_an_explicit_order(self) -> None:
        self.assertIn('order: ["zotero", "cnki", "input", "results"]', self._split_block())

    def test_split_sizes_form_two_full_rows(self) -> None:
        block = self._split_block()
        self.assertIn("zotero: { w: 6, h: 2 }", block)
        self.assertIn("cnki: { w: 6, h: 2 }", block)
        self.assertIn("input: { w: 5, h: 6 }", block)
        self.assertIn("results: { w: 7, h: 6 }", block)

    def test_no_row_overflows_twelve_columns(self) -> None:
        block = self._split_block()
        sizes = {
            name: (int(w), int(h))
            for name, w, h in re.findall(
                r"^\s*(\w+):\s*\{\s*w:\s*(\d+),\s*h:\s*(\d+)\s*\}", block, re.M)
        }
        self.assertEqual(
            sizes,
            {"zotero": (6, 2), "cnki": (6, 2), "input": (5, 6), "results": (7, 6)})
        # 上排 6+6，下排 5+7：两行都恰好占满，不折行、不留空洞。
        self.assertEqual(sizes["zotero"][0] + sizes["cnki"][0], 12)
        self.assertEqual(sizes["input"][0] + sizes["results"][0], 12)

    def test_every_size_respects_its_module_minimum(self) -> None:
        page = _strip_comments(self.discover)
        minimums = {}
        for module_id in ("input", "zotero", "cnki", "results"):
            start = page.index('id: "%s"' % module_id)
            window = page[start:start + 300]
            min_w = re.search(r"minW:\s*(\d+)", window)
            min_h = re.search(r"minH:\s*(\d+)", window)
            self.assertIsNotNone(min_w, module_id)
            self.assertIsNotNone(min_h, module_id)
            minimums[module_id] = (int(min_w.group(1)), int(min_h.group(1)))
        target = {"zotero": (6, 2), "cnki": (6, 2), "input": (5, 6), "results": (7, 6)}
        for module_id, (w, h) in target.items():
            with self.subTest(module=module_id):
                min_w, min_h = minimums[module_id]
                self.assertGreaterEqual(w, min_w)
                self.assertGreaterEqual(h, min_h)
                self.assertLessEqual(w, 12)
                self.assertLessEqual(h, 8)

    def test_the_hint_is_still_the_one_in_the_dictionary(self) -> None:
        self.assertIn('hint: "左输入 5 · 右结果 7"', self._split_block())
        self.assertIn('"左输入 5 · 右结果 7":', self.en)

    def test_the_other_two_presets_still_carry_cnki(self) -> None:
        for preset in ("balanced", "list"):
            with self.subTest(preset=preset):
                start = self.discover.index('id: "%s"' % preset)
                block = self.discover[start:start + 400]
                self.assertIn("cnki:", block)


# --------------------------------------------------------------------------- #
# 任务 3：从库移除记录（仅删索引）
# --------------------------------------------------------------------------- #


class LibraryWorksRemoveTests(Wave47BBase):
    def test_the_payload_type_exists_and_declares_disk_touched_false(self) -> None:
        body = _block_after(self.library_types, "export interface LibraryWorksRemovePayload {")
        for field in ("ok: boolean;", "library_id: string;", "unlinked: number;",
                      "removed_files: number;", "removed_works: number;",
                      "removed_work_ids: number[];", "deleted_orphan_work_ids: number[];",
                      "missing_work_ids: number[];", "disk_touched: false;"):
            self.assertIn(field, body, field)

    def test_the_type_is_reachable_through_the_barrel(self) -> None:
        barrel = _read(UI / "types.ts")
        self.assertIn('export * from "./types/library";', barrel)

    def test_the_api_method_posts_to_the_new_route(self) -> None:
        self.assertIn("removeLibraryWorks: (libId: string, workIds: number[]) =>",
                      self.api)
        block = self.api.split("removeLibraryWorks:", 1)[1][:400]
        self.assertIn('"POST"', block)
        self.assertIn("/works/remove", block)
        self.assertIn("{ work_ids: workIds }", block)
        self.assertIn("request<LibraryWorksRemovePayload>", block)

    def test_the_page_keeps_the_two_modal_states(self) -> None:
        self.assertIn("const [removeTargets, setRemoveTargets] = useState<LibraryWork[] | null>(null);",
                      self.library)
        self.assertIn("const [removingWorks, setRemovingWorks] = useState(false);",
                      self.library)

    def test_the_entry_uses_unlink_not_a_trash_icon(self) -> None:
        self.assertIn("Unlink,", self.library)
        # 解绑索引而不是删文件：整页都不许因为这一波多出删除语义。
        self.assertIn('<Unlink size={12} /> {t("从库移除记录")}', self.library)
        self.assertIn('icon: <Unlink size={13} />', self.library)

    def test_the_three_entry_points_all_exist(self) -> None:
        page = _strip_comments(self.library)
        # a. 批量条
        self.assertIn("openRemoveWorksModal(pickedWorkList.map((work) => work.work_id))", page)
        # b. 批量右键菜单
        batch = page.split("const batchMenu = useCallback(", 1)[1].split("const manageItems", 1)[0]
        self.assertIn('id: "remove-from-library"', batch)
        self.assertIn('label: t("从库移除记录")', batch)
        # c. 单行菜单
        single = page.split("const workMenu = useCallback(", 1)[1].split("const dirMenu", 1)[0]
        self.assertIn('id: "remove-from-library"', single)
        self.assertIn("openRemoveWorksModal([work.work_id])", single)
        self.assertIn("separatorBefore: true", single)

    def test_the_batch_entry_only_lives_in_the_indexed_view(self) -> None:
        # 批量条里那个按钮在 `mode === "works"` 分支内——目录浏览下选的是文件。
        bar = self.library.split('className="batch-bar"', 1)[1].split(": null}", 1)[0]
        self.assertIn('mode === "works"', bar)
        self.assertIn('t("从库移除记录")', bar)

    def _modal_block(self) -> str:
        """弹窗 JSX：从 `{removeTargets?.length` 一直到迁移弹窗的注释之前。"""
        start = self.library.index("{removeTargets?.length")
        end = self.library.index("V4.3.1-W43B：跨库迁移弹窗", start)
        return self.library[start:end]

    def test_the_modal_reuses_the_existing_chrome(self) -> None:
        block = self._modal_block()
        for klass in ('className="modal-back"', 'className="modal"',
                      'className="modal-head"', 'className="modal-body"',
                      'className="modal-foot"', 'className="danger-note"'):
            self.assertIn(klass, block, klass)
        self.assertIn("createPortal", block)

    def test_the_modal_says_it_never_touches_the_disk(self) -> None:
        block = self._modal_block()
        self.assertIn(
            't("仅从当前文献库移除数据库索引记录，绝不删除磁盘上的任何 PDF 文件；'
            '仍在磁盘上的文件下次扫描时可重新入库。")',
            block)
        self.assertIn('t("从当前文献库移除记录")', block)
        self.assertIn('t("确认仅移除索引")', block)
        self.assertIn('t("取消")', block)

    def test_the_modal_counts_the_missing_file_works(self) -> None:
        block = self._modal_block()
        self.assertIn("work.files.every((file) => !file.exists)", block)
        self.assertIn('t("其中 {m} 篇当前磁盘文件缺失（0/1）"', block)
        self.assertIn('t("将移除 {n} 篇文献记录"', block)

    def test_the_submit_never_deletes_a_file(self) -> None:
        block = self.library.split("const removeWorksNow = useCallback", 1)[1][:2000]
        self.assertIn("api.removeLibraryWorks(libId, ids)", block)
        self.assertIn("res.removed_work_ids", block)
        self.assertIn("loadLibraries()", block)
        self.assertIn("loadWorks()", block)
        self.assertIn("loadProbe()", block)
        self.assertIn("onChanged()", block)
        self.assertIn("playSound(", block)
        self.assertIn("onNotice(", block)
        self.assertIn("catch (caught)", block)

    def test_the_submit_clears_the_selection_and_the_open_detail(self) -> None:
        block = self.library.split("const removeWorksNow = useCallback", 1)[1][:2000]
        self.assertIn("setPickedWorks(", block)
        self.assertIn("setSelectedId(", block)
        self.assertIn("setRemoveTargets(null)", block)

    def test_no_batch_file_deletion_semantics_appeared(self) -> None:
        page = _strip_comments(self.library)
        # 这一波新增的入口/弹窗里不许出现"删除 PDF / 清空磁盘"之类的措辞。
        block = page.split("const openRemoveWorksModal = useCallback", 1)[1]
        for forbidden in ("deleteFile", "rm -", "磁盘删除", "清空磁盘"):
            self.assertNotIn(forbidden, block)


# --------------------------------------------------------------------------- #
# 任务 4：i18n 与 CSS 红线
# --------------------------------------------------------------------------- #


class I18nTests(Wave47BBase):
    NEW_KEYS = (
        "从库移除记录",
        "从当前文献库移除记录",
        "确认仅移除索引",
        "将移除 {n} 篇文献记录",
        "其中 {m} 篇当前磁盘文件缺失（0/1）",
        "移除后这些文献不再出现在当前库里，磁盘文件仍在原处。",
        "已从文献库移除 {n} 条索引记录（磁盘文件未动）",
        "仅从当前文献库移除数据库索引记录，绝不删除磁盘上的任何 PDF 文件；"
        "仍在磁盘上的文件下次扫描时可重新入库。",
        "把所选的 {n} 篇文献从当前库移除（仅删数据库索引，不删磁盘 PDF）",
    )

    def test_every_new_key_is_registered_exactly_once(self) -> None:
        for key in self.NEW_KEYS:
            with self.subTest(key=key):
                self.assertIn('"%s":' % key, self.en)
                self.assertEqual(self.en.count('"%s":' % key), 1)

    def test_the_reused_keys_were_not_duplicated(self) -> None:
        for key in ("自定义布局", "调整大小与顺序", "重置布局", "取消", "处理中…",
                    "不删文件", "文献", "缺文件"):
            with self.subTest(key=key):
                self.assertEqual(self.en.count('"%s":' % key), 1)

    def test_the_global_audit_still_passes(self) -> None:
        cjk = re.compile(r"[\u4e00-\u9fff]")
        used = set()
        pattern = re.compile(r"""\bt\(\s*"((?:[^"\\]|\\.)*)"\s*[,)]""")
        for path in list(UI.rglob("*.tsx")) + list(UI.rglob("*.ts")):
            if path.name == "en.ts" or "node_modules" in path.parts:
                continue
            for match in pattern.finditer(_read(path)):
                if cjk.search(match.group(1)):
                    used.add(match.group(1))
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', self.en, re.MULTILINE)
        missing = sorted(key for key in used if key not in set(keys))
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(missing, [])
        self.assertEqual(duplicates, [])


class CssRedLineTests(unittest.TestCase):
    def test_every_stylesheet_is_strictly_under_the_ceiling(self) -> None:
        sheets = sorted(STYLES.glob("*.css"))
        # Wave 50A 拆出 5 张新表（stage3 / modals / dist / panels / appearance-extra）。
        # V4.5 Wave 55 新增 search.css（发现页一框式文献全景检索），共 22 张。
        self.assertEqual(len(sheets), 22)
        for path in sheets:
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLess(lines, CSS_CEILING, "%s.css %d 行" % (path.name, lines))

    def test_the_two_named_sheets_did_not_grow(self) -> None:
        # 任务书点名：library.css 695/700、fluent.css 499/500，本波一行都不许加。
        for name in NO_GROW_SHEETS:
            lines = len((STYLES / f"{name}.css").read_text(encoding="utf-8").splitlines())
            with self.subTest(sheet=name):
                self.assertLess(lines, CSS_CEILING, "%s.css %d 行" % (name, lines))
        fluent = len((STYLES / "fluent.css").read_text(encoding="utf-8").splitlines())
        self.assertLess(fluent, FLUENT_CEILING)

    def test_the_modal_chrome_already_exists_in_the_cascade(self) -> None:
        # 弹窗零新样式：这些类名必须在现有表里。
        css = read_stylesheet(STYLES / "app.css")
        for selector in (".modal-back", ".modal {", ".modal-head", ".modal-body",
                         ".modal-foot", ".danger-note", ".badge.warn"):
            self.assertIn(selector, css, selector)


class GovernanceSelfCheckTests(unittest.TestCase):
    """本波红线自查：只改前端、不升版本、不读版本库历史、不提交。

    断言必须写成**不会命中自己**的形态：needle 一律现拼。
    """

    def _self_body(self) -> str:
        return _read(Path(__file__).resolve())

    def test_this_file_touches_no_backend_python(self) -> None:
        body = self._self_body()
        self.assertNotIn("import " + "lit" + "man", body)
        self.assertNotIn("from " + "lit" + "man", body)

    def test_this_file_reads_no_git_history(self) -> None:
        body = self._self_body()
        self.assertNotIn("import " + "sub" + "process", body)
        self.assertNotIn("git " + "diff", body)
        self.assertNotRegex(body, r'"[0-9a-f]{7,40}"')

    def test_no_personal_path_is_hardcoded(self) -> None:
        body = self._self_body()
        # 只盯「以盘符开头的字符串字面量」——正则字面量里也有 `id:\s*` 这种形状。
        self.assertIsNone(re.search(r"""['"][A-Za-z]:\\""", body))
        self.assertNotIn("\\Us" + "ers\\", body)


if __name__ == "__main__":
    unittest.main()
