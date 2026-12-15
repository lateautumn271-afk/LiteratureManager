"""V4.4 Wave 50A：CSS 彻底解围、目录视图虚拟滚动与前端源码聚合读取基建。

这一波**只动 `ui/` 与 `tests/`**：`src/` 一个字没改、不升版本号、不读版本库历史、
不提交。验收分四组：

1. **CSS 解围**：`library.css` / `pipeline.css` / `pages.css` / `workspace.css` /
   `appearance.css` 五张紧绷表各拆出一张功能域新表（``modals`` / ``stage3`` /
   ``panels`` / ``dist`` / ``appearance-extra``），新表紧跟宿主表 import，层叠顺序与
   拆分前等价；全仓每张表都回到安全区（严格 ``< 700``、本波目标 ``≤ 550``），
   ``fluent.css`` 仍然 ``< 500`` 且排在级联最末位。
2. **`LibraryPage.tsx` 目录浏览视图**接上 `<VirtualRows>`，多选 / 框选 / 右键 / 键盘
   交互锚点一个不少。
3. **`tests/ui_source.py`**：为 Wave 50B 拆页面铺路——单文件零副作用、局部子模块递归
   拼接、防环、不越出页面专属子目录。
4. **红线自查**：不 import 后端、不读版本库历史、无个人路径。

全程离线：只读源码文本，不起服务、不联网、不打包。
"""

from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tests.style_source import read_stylesheet  # noqa: E402
from tests.ui_source import read_page_source  # noqa: E402

UI = REPO / "ui" / "src"
PAGES = UI / "pages"
STYLES = UI / "styles"

CSS_CEILING = 700
#: 本波的目标线：解围之后每张表都该有充裕余量。
CSS_TARGET = 550
FLUENT_CEILING = 500

#: (新表, 宿主表)：新表必须紧跟宿主表 import。
NEW_SHEETS = (
    ("stage3", "pipeline"),
    ("modals", "library"),
    ("dist", "workspace"),
    ("panels", "pages"),
    ("appearance-extra", "appearance"),
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _strip_comments(text: str) -> str:
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


class CssReliefTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.entry = _read(STYLES / "app.css")
        cls.wave13 = _read(REPO / "tests" / "test_v3_wave13.py")
        cls.cascade = _read(STYLES / "app.css")

    def _expected_cascade(self) -> list:
        block = self.wave13[self.wave13.index("EXPECTED_CASCADE = ["):
                             self.wave13.index("def _strip_comments")]
        return re.findall(r'"([a-z0-9-]+)"', block)

    def test_every_stylesheet_is_strictly_under_the_ceiling(self) -> None:
        for path in sorted(STYLES.glob("*.css")):
            lines = len(_read(path).splitlines())
            with self.subTest(sheet=path.name):
                self.assertLess(lines, CSS_CEILING, "%s %d 行" % (path.name, lines))

    def test_every_stylesheet_is_back_in_the_safe_zone(self) -> None:
        for path in sorted(STYLES.glob("*.css")):
            lines = len(_read(path).splitlines())
            with self.subTest(sheet=path.name):
                self.assertLessEqual(lines, CSS_TARGET, "%s %d 行" % (path.name, lines))

    def test_fluent_still_sits_last_and_under_its_own_cap(self) -> None:
        lines = len(_read(STYLES / "fluent.css").splitlines())
        self.assertLess(lines, FLUENT_CEILING, "fluent.css %d 行" % lines)
        imports = re.findall(r'@import\s+"\./([^"]+)\.css";', _strip_comments(self.entry))
        self.assertEqual(imports[-1], "fluent")

    def test_the_five_new_sheets_exist_and_are_not_stubs(self) -> None:
        for name, _host in NEW_SHEETS:
            path = STYLES / ("%s.css" % name)
            with self.subTest(sheet=name):
                self.assertTrue(path.is_file(), name)
                self.assertGreater(len(_read(path).splitlines()), 40, name)

    def test_each_new_sheet_is_imported_right_after_its_host(self) -> None:
        imports = re.findall(r'@import\s+"\./([^"]+)\.css";', _strip_comments(self.entry))
        for name, host in NEW_SHEETS:
            with self.subTest(sheet=name):
                self.assertIn(name, imports)
                self.assertEqual(imports[imports.index(name) - 1], host,
                                 "%s 必须紧跟 %s" % (name, host))

    def test_the_cascade_registry_knows_the_new_sheets_in_the_same_order(self) -> None:
        expected = self._expected_cascade()
        imports = re.findall(r'@import\s+"\./([^"]+)\.css";', _strip_comments(self.entry))
        self.assertEqual(imports, expected)
        for name, host in NEW_SHEETS:
            with self.subTest(sheet=name):
                self.assertLess(expected.index(host), expected.index(name))

    def test_the_expansion_is_balanced_and_keeps_every_sentinel(self) -> None:
        css = read_stylesheet(STYLES / "app.css")
        self.assertEqual(css.count("{"), css.count("}"))
        self.assertNotIn("@import", _strip_comments(css))
        for sentinel in (".modal-back", ".stage2-diag-row", ".adopt-panel",
                         ".dist-row", ".sound-volume"):
            with self.subTest(sentinel=sentinel):
                self.assertIn(sentinel, css)

    def test_the_split_sheets_explain_where_their_rules_came_from(self) -> None:
        for name, host in NEW_SHEETS:
            text = _read(STYLES / ("%s.css" % name))
            with self.subTest(sheet=name):
                self.assertIn(host, text, "%s 没写明自己从哪张表拆出来" % name)


class LibraryBrowseVirtualRowsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.page = read_page_source(PAGES / "LibraryPage.tsx")
        cls.body = _strip_comments(cls.page)

    def _browse_tbody(self) -> str:
        """目录表的 `<tbody>`：以 `ref={browseWrapRef}` 为锚（文献表在它前面）。"""
        start = self.body.index("ref={browseWrapRef}")
        return self.body[self.body.index("<tbody>", start):self.body.index("</tbody>", start)]

    def test_virtual_rows_is_imported_from_the_shared_component(self) -> None:
        self.assertIn('import VirtualRows from "../components/VirtualRows";', self.page)

    def test_the_browse_table_is_windowed(self) -> None:
        self.assertIn("const browseRows = useMemo(", self.body)
        self.assertIn('...(browse?.dirs ?? []).map((dir) => ({ kind: "dir" as const, dir }))',
                      self.body)
        self.assertIn('...(browse?.files ?? []).map((file) => ({ kind: "file" as const, file }))',
                      self.body)
        self.assertIn("const browseWrapRef = useRef<HTMLDivElement>(null);", self.body)
        table = self._browse_tbody()
        self.assertIn("<VirtualRows", table)
        self.assertIn("items={browseRows}", table)
        self.assertIn("scrollContainerRef={browseWrapRef}", table)
        self.assertIn("rowHeight={36}", table)
        self.assertIn("colSpan={multiSelect ? 5 : 4}", table)

    def test_the_old_inline_maps_are_gone_from_the_tbody(self) -> None:
        table = self._browse_tbody()
        self.assertNotIn("(browse?.dirs ?? []).map(", table)
        self.assertNotIn("(browse?.files ?? []).map(", table)

    def test_every_row_interaction_survives(self) -> None:
        table = self._browse_tbody()
        for needle in ('onClick={(event) => handleFileClick(event, file)}',
                       'onPointerEnter={() => brushEnter("browse", file.rel_path)}',
                       'beginBrush("browse", file.rel_path, checked)',
                       "onClick={(event) => handleFileCheckClick(event, file)}",
                       "onDoubleClick={() => void openDir(dirname(file.rel_path))}",
                       "onDoubleClick={() => void openDir(dir.rel_path)}",
                       "openMenu(event, dirMenu(dir.name, dir.rel_path))",
                       "browseFileMenu(file.name, file.rel_path)",
                       "const checked = pickedFiles.has(file.rel_path);",
                       'className={`is-clickable${checked ? " is-selected" : ""}`}'):
            with self.subTest(needle=needle):
                self.assertIn(needle, table)

    def test_the_works_view_is_untouched(self) -> None:
        # 本波只接目录浏览视图：文献表（works）的渲染契约一个字不改。
        self.assertIn('brushKind === "works" ? " is-brush-selecting" : ""', self.body)


class UiSourceTests(unittest.TestCase):
    def _tree(self, root: Path, files: dict) -> None:
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def test_a_page_without_local_submodules_returns_its_text_verbatim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root, {"pages/DemoPage.tsx": 'import X from "../components/X";\nconst A = 1;\n'})
            source = read_page_source(root / "pages" / "DemoPage.tsx")
        self.assertEqual(source, 'import X from "../components/X";\nconst A = 1;\n')

    def test_local_submodules_are_inlined_recursively_in_declaration_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root, {
                "pages/DemoPage.tsx": 'import { Part } from "./demo/Part";\nconst ENTRY = 1;\n',
                "pages/demo/Part.tsx": 'import { Sub } from "./Sub";\nconst PART = 2;\n',
                "pages/demo/Sub.ts": "const SUB = 3;\n",
            })
            source = read_page_source(root / "pages" / "DemoPage.tsx")
        self.assertIn("const ENTRY = 1;", source)
        self.assertIn("const PART = 2;", source)
        self.assertIn("const SUB = 3;", source)
        self.assertLess(source.index("const ENTRY = 1;"), source.index("const PART = 2;"))
        self.assertLess(source.index("const PART = 2;"), source.index("const SUB = 3;"))

    def test_a_cycle_terminates_and_inlines_each_file_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root, {
                "pages/DemoPage.tsx": 'import { A } from "./demo/A";\nconst ENTRY = 1;\n',
                "pages/demo/A.tsx": 'import { B } from "./B";\nconst A = 2;\n',
                "pages/demo/B.tsx": 'import { A } from "./A";\nconst B = 3;\n',
            })
            source = read_page_source(root / "pages" / "DemoPage.tsx")
        self.assertEqual(source.count("const A = 2;"), 1)
        self.assertEqual(source.count("const B = 3;"), 1)

    def test_shared_and_sibling_modules_are_never_inlined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root, {
                "pages/DemoPage.tsx": (
                    'import { Shared } from "../components/Shared";\n'
                    'import { Other } from "./OtherPage";\n'
                    'import { Local } from "./demo/Local";\n'
                    "const ENTRY = 1;\n"
                ),
                "pages/OtherPage.tsx": "const OTHER = 9;\n",
                "components/Shared.tsx": "const SHARED = 8;\n",
                "pages/demo/Local.tsx": "const LOCAL = 7;\n",
            })
            source = read_page_source(root / "pages" / "DemoPage.tsx")
        self.assertIn("const LOCAL = 7;", source)
        self.assertNotIn("const OTHER = 9;", source)
        self.assertNotIn("const SHARED = 8;", source)

    def test_an_extension_less_directory_specifier_resolves_to_index(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root, {
                "pages/DemoPage.tsx": 'import { Barrel } from "./demo";\nconst ENTRY = 1;\n',
                "pages/demo/index.tsx": 'export { Barrel } from "./Barrel";\n',
                "pages/demo/Barrel.tsx": "const BARREL = 4;\n",
            })
            source = read_page_source(root / "pages" / "DemoPage.tsx")
        self.assertIn("const BARREL = 4;", source)

    def test_the_real_pages_still_read_as_single_files(self) -> None:
        # Wave 50B-1 已经把 AcquirePage / LibraryPage 拆进各自的页面子目录，
        # Wave 50B-2 又拆了 DiscoverPage——「整页只有入口一个文件」对三个大页面
        # 都不再成立。那条断言守的其实是 **read_page_source 从不改写入口文本**
        # 这个不变量，这里按新形态重述：入口文本必须原样出现在最前面，一个字节
        # 都不动，且内联之后确实更长（子模块真的被接上了）。
        for name in ("AcquirePage.tsx", "LibraryPage.tsx", "DiscoverPage.tsx"):
            path = PAGES / name
            with self.subTest(page=name):
                entry = _read(path)
                source = read_page_source(path)
                self.assertTrue(source.startswith(entry),
                                "%s 的入口文本被 read_page_source 改写了" % name)
                self.assertGreater(len(source), len(entry),
                                   "%s 的页面子目录没有被内联进来" % name)


class GovernanceSelfCheckTests(unittest.TestCase):
    """本波红线：只改前端与测试、不升版本、不读版本库历史、不提交。

    needle 一律现拼，免得断言命中自己。
    """

    def _self_body(self) -> str:
        return _read(Path(__file__).resolve())

    def test_this_test_file_imports_no_backend_module(self) -> None:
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
        self.assertIsNone(re.search(r"""['"][A-Za-z]:\\""", body))
        self.assertNotIn("\\Us" + "ers\\", body)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
