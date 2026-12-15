"""V4.4 Wave 50B：三个大页面按领域拆成「入口壳 + 页面专属子目录」。

这一波**只动 `ui/` 与 `tests/`**：`src/` 一个字没改、不升版本号、不读版本库历史、
不提交。验收分四组：

1. **入口壳瘦身**：`AcquirePage.tsx` / `LibraryPage.tsx` / `DiscoverPage.tsx` 各自回到
   明确的行数上限之内——它们现在只负责把领域 hook 的结果拼成布局，领域本身在子目录里。
2. **子模块有界**：``pages/{acquire,library,discover}/`` 非空，且每一个 ``.ts`` /
   ``.tsx`` 都严格 ``≤ 800`` 行。拆分是按领域切的（constants / hook / 纯展示组件），
   不是把一个长文件机械截成几段。
3. **聚合读取仍然诚实**：``read_page_source()`` 必须把入口文本原样放在最前面、一个
   字节都不改，同时真的把子模块接进来——契约测试读的就是这份「编译器眼里的文本」。
4. **红线自查**：样式表天花板没被这一波撑破、本文件不 import 后端、不读版本库历史、
   不硬编码个人路径。

全程离线：只读源码文本，不起服务、不联网、不打包。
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

UI = REPO / "ui" / "src"
PAGES = UI / "pages"
STYLES = UI / "styles"

#: 入口壳行数上限：AcquirePage 1,150 / LibraryPage 1,250 / DiscoverPage 1,250。
ENTRY_CEILING = {
    "AcquirePage.tsx": 1150,
    "LibraryPage.tsx": 1250,
    "DiscoverPage.tsx": 1250,
}

#: 页面专属子目录：入口壳拆出去的领域模块都住在这里。
PAGE_SUBDIRS = ("acquire", "library", "discover")

#: 子模块行数上限。拆分按领域切，不是按行数截断。
MODULE_CEILING = 800

CSS_CEILING = 700
FLUENT_CEILING = 500


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _lines(path: Path) -> int:
    return len(_read(path).splitlines())


# --------------------------------------------------------------------------- #
# 1. 入口壳瘦身
# --------------------------------------------------------------------------- #


class EntryShellTests(unittest.TestCase):
    def test_every_entry_shell_stays_under_its_ceiling(self) -> None:
        for name, ceiling in ENTRY_CEILING.items():
            path = PAGES / name
            with self.subTest(page=name):
                self.assertTrue(path.is_file(), "%s 不见了" % name)
                lines = _lines(path)
                self.assertLessEqual(lines, ceiling,
                                     "%s 有 %d 行，超过入口壳上限 %d" % (name, lines, ceiling))

    def test_the_entry_shells_still_own_the_layout(self) -> None:
        """入口壳负责拼布局：网格、布局槽位与表格/列表的渲染点必须留在入口。"""
        for name in ENTRY_CEILING:
            body = _read(PAGES / name)
            with self.subTest(page=name):
                self.assertIn("import { useLayoutSlot }", body)
                self.assertIn("useLayoutSlot({", body)
                self.assertIn("import ModuleGrid", body)


# --------------------------------------------------------------------------- #
# 2. 子模块有界
# --------------------------------------------------------------------------- #


class PageSubmoduleTests(unittest.TestCase):
    def test_every_page_subdirectory_exists_and_is_not_empty(self) -> None:
        for subdir in PAGE_SUBDIRS:
            path = PAGES / subdir
            with self.subTest(subdir=subdir):
                self.assertTrue(path.is_dir(), "pages/%s/ 不存在" % subdir)
                modules = sorted(p for p in path.iterdir()
                                 if p.suffix in (".ts", ".tsx"))
                self.assertTrue(modules, "pages/%s/ 是空的" % subdir)

    def test_no_submodule_grew_past_the_module_ceiling(self) -> None:
        for subdir in PAGE_SUBDIRS:
            for path in sorted((PAGES / subdir).iterdir()):
                if path.suffix not in (".ts", ".tsx"):
                    continue
                with self.subTest(module="%s/%s" % (subdir, path.name)):
                    lines = _lines(path)
                    self.assertLessEqual(
                        lines, MODULE_CEILING,
                        "%s/%s 有 %d 行，超过子模块上限 %d"
                        % (subdir, path.name, lines, MODULE_CEILING))

    def test_the_entry_shell_actually_imports_its_submodules(self) -> None:
        """拆分不能是「把代码挪走就没人用」：入口必须真的从子目录导入。"""
        for subdir in PAGE_SUBDIRS:
            entry = PAGES / ("%sPage.tsx" % subdir.capitalize())
            body = _read(entry)
            with self.subTest(page=entry.name):
                self.assertRegex(body, r'from\s+"\./%s/' % subdir,
                                 "%s 没有从 ./%s/ 导入任何模块" % (entry.name, subdir))


# --------------------------------------------------------------------------- #
# 3. 聚合读取仍然诚实
# --------------------------------------------------------------------------- #


class AggregatedSourceTests(unittest.TestCase):
    def test_the_entry_text_is_never_rewritten(self) -> None:
        for name in ENTRY_CEILING:
            path = PAGES / name
            with self.subTest(page=name):
                entry = _read(path)
                source = read_page_source(path)
                self.assertTrue(source.startswith(entry),
                                "%s 的入口文本被 read_page_source 改写了" % name)

    def test_the_submodules_really_get_inlined(self) -> None:
        for subdir in PAGE_SUBDIRS:
            entry = PAGES / ("%sPage.tsx" % subdir.capitalize())
            with self.subTest(page=entry.name):
                source = read_page_source(entry)
                self.assertGreater(len(source), len(_read(entry)),
                                   "%s 的子目录没有被内联进来" % entry.name)
                # 入口自己声明的每一个页面专属导入，都必须真的出现在聚合文本里。
                for specifier in re.findall(r'from\s+"(\./%s/[^"]+)"' % subdir,
                                            _read(entry)):
                    self.assertIn(specifier, source)


# --------------------------------------------------------------------------- #
# 4. 红线自查
# --------------------------------------------------------------------------- #


class StylesheetCeilingTests(unittest.TestCase):
    def test_no_stylesheet_grew_past_the_ceiling(self) -> None:
        for path in sorted(STYLES.glob("*.css")):
            with self.subTest(sheet=path.name):
                lines = _lines(path)
                self.assertLess(lines, CSS_CEILING,
                                "%s 有 %d 行，撑破了 %d 行天花板" % (path.name, lines, CSS_CEILING))

    def test_fluent_stays_under_its_own_ceiling(self) -> None:
        lines = _lines(STYLES / "fluent.css")
        self.assertLess(lines, FLUENT_CEILING, "fluent.css 有 %d 行" % lines)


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
