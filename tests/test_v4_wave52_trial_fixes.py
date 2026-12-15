"""V4.4 Wave 52：实机体验反馈修复（发现页计数竞态 + 跨页库列表同步 + 目标库闸门排版）。

三组源码契约 + 一组红线自查，全部静态（只读源码文本，不起服务、不联网、不打包）：

1. **解析后计数停在 0 的竞态**：`useDiscoverSession` 的 `loadSessionPage` 带单调请求序号
   （旧请求晚到不反盖）、支持 `overrideSessionId`；`refreshSession` 同步服务端统计；
   `useDiscoverTask.applyTerminal` 先毫秒级预填 `counts` / `tier_counts`，再显式重拉第 1 页；
   `useDiscoverCnki.captureCnki` 接管新会话时同步这份摘要的统计。
2. **跨页库列表不实时同步**：`App.tsx` 持有 `librariesVersion` 并传给发现页与下载页；
   `useDiscoverZotero` 暴露 `refreshLibraries`，在版本变化与打开闸门时重拉；
   `AcquirePage` 在版本变化与两种闸门（start / import）打开时重拉。
3. **多库排版精修**：两处 `.library-gate` 都拆成 `.library-gate-head`（徽章 + 提示 + 取消）
   + `.library-gate-list`（折行/滚动）；`downloaders.css` 定义四条规则且保留 warn 语义色。

红线：只改 `ui/` 与 `tests/`；样式表天花板、入口壳与子模块行数上限原样成立；
本文件不 import 后端、不硬编码个人路径。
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
DISCOVER = PAGES / "discover"
ACQUIRE = PAGES / "acquire"

CSS_CEILING = 700
FLUENT_CEILING = 500
MODULE_CEILING = 800
ENTRY_CEILING = {
    "AcquirePage.tsx": 1150,
    "LibraryPage.tsx": 1250,
    "DiscoverPage.tsx": 1250,
}
PAGE_SUBDIRS = ("acquire", "library", "discover")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _lines(path: Path) -> int:
    return len(_read(path).splitlines())


def _block_after(text: str, head: str, tail: str) -> str:
    """取 ``head`` 之后、到 ``tail`` 之前的那一段。"""
    assert head in text, head
    body = text.split(head, 1)[1]
    assert tail in body, tail
    return body.split(tail, 1)[0]


def _rule(css: str, selector: str) -> str:
    """取 `selector { … }` 规则体（selector 精确匹配，`{` 前一个空格）。"""
    marker = selector + " {"
    assert marker in css, marker
    start = css.index(marker) + len(marker)
    end = css.index("}", start)
    return css[start:end]


# --------------------------------------------------------------------------- #
# 1. Bug 1：解析完成后计数停在 0 的竞态
# --------------------------------------------------------------------------- #


class Bug1SessionCountsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.session = _read(DISCOVER / "useDiscoverSession.ts")
        cls.task = _read(DISCOVER / "useDiscoverTask.ts")
        cls.cnki = _read(DISCOVER / "useDiscoverCnki.ts")
        cls.discover = read_page_source(PAGES / "DiscoverPage.tsx")

    def test_load_page_has_a_monotonic_sequence_guard(self) -> None:
        body = self.session
        self.assertIn("const loadSeqRef = useRef(0);", body)
        self.assertIn("const seq = ++loadSeqRef.current;", body)
        # 每一处 await 之后都要有同一个守卫：旧请求不许覆盖新数据。
        self.assertGreaterEqual(body.count("if (seq !== loadSeqRef.current) return;"), 3)
        # 只有最新请求才有资格关掉 busy，避免旧请求提前关掉新请求的忙碌态。
        self.assertIn("if (seq === loadSeqRef.current) setSessionBusy(false);", body)

    def test_load_page_accepts_an_override_session_id(self) -> None:
        body = self.session
        self.assertIn(
            "const loadSessionPage = useCallback(async (append: boolean, overrideSessionId?: string) => {",
            body,
        )
        self.assertIn("const activeId = overrideSessionId ?? sessionId;", body)
        self.assertIn("if (!activeId) return;", body)
        # 请求一律打到 activeId，不再直接用闭包里的 sessionId。
        self.assertIn("api.discoverSessionRows(activeId, base)", body)
        self.assertIn("api.discoverSessionRows(activeId, {", body)

    def test_refresh_session_syncs_the_server_counts(self) -> None:
        block = _block_after(
            self.session,
            "const refreshSession = useCallback(async (id: string) => {",
            "  }, [payloadOfSession]);",
        )
        self.assertIn("setServerCounts(payload.session.counts);", block)
        self.assertIn("setServerTierCounts(payload.session.tier_counts);", block)

    def test_apply_terminal_prefills_counts_and_force_reloads_first_page(self) -> None:
        body = self.task
        self.assertIn(
            "loadSessionPage: (append: boolean, overrideSessionId?: string) => Promise<void>;",
            body,
        )
        self.assertIn("const loadSessionPageRef = useRef(loadSessionPage);", body)
        block = _block_after(
            body,
            "const applyTerminal = useCallback((snapshot: DiscoverTaskSnapshot) => {",
            "  }, [t, resetAdjudicationState",
        )
        # 0ms 预填：终态 payload 自带统计，绝不先闪一下 0。
        self.assertIn("if (payload.counts) setServerCounts(payload.counts);", block)
        self.assertIn("if (payload.tier_counts) setServerTierCounts(payload.tier_counts);", block)
        # 再显式重拉第 1 页（sessionId 字符串没变，effect 不会自己重跑）。
        self.assertIn("void refreshSession(landedSession);", block)
        self.assertIn("void loadSessionPageRef.current(false, landedSession);", block)

    def test_discover_page_wires_load_session_page_into_the_task_hook(self) -> None:
        block = _block_after(
            self.discover,
            "const taskApi = useDiscoverTask({",
            "  });",
        )
        self.assertIn("loadSessionPage: sessionApi.loadSessionPage,", block)

    def test_cnki_capture_syncs_the_new_sessions_counts(self) -> None:
        block = _block_after(
            self.cnki,
            "const captureCnki = useCallback(async () => {",
            "}, [cnkiBusy",
        )
        self.assertIn("setServerCounts(summary.counts);", block)
        self.assertIn("setServerTierCounts(summary.tier_counts);", block)


# --------------------------------------------------------------------------- #
# 2. Bug 2：新增/删除/重命名文献库后两页不刷新
# --------------------------------------------------------------------------- #


class Bug2LibrariesSyncTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = _read(UI / "App.tsx")
        cls.zotero = _read(DISCOVER / "useDiscoverZotero.ts")
        cls.discover = read_page_source(PAGES / "DiscoverPage.tsx")
        cls.acquire = read_page_source(PAGES / "AcquirePage.tsx")

    def test_app_owns_libraries_version_and_passes_it_to_both_pages(self) -> None:
        app = self.app
        self.assertIn("const [librariesVersion, setLibrariesVersion] = useState(0);", app)
        self.assertIn("setLibrariesVersion((v) => v + 1);", app)
        self.assertIn("onChanged={handleLibraryChanged}", app)
        block = _block_after(app, "const handleLibraryChanged = useCallback(() => {", "}, [refreshOverview]);")
        self.assertIn("refreshOverview();", block)
        self.assertIn("setLibrariesVersion((v) => v + 1);", block)
        # 发现页与下载页都要拿到这个版本号。
        self.assertEqual(app.count("librariesVersion={librariesVersion}"), 2)

    def test_discover_zotero_exposes_refresh_and_reacts_to_the_version(self) -> None:
        body = self.zotero
        self.assertIn("librariesVersion = 0,", body)
        self.assertIn("const refreshLibraries = useCallback(async () => {", body)
        self.assertIn("void refreshLibraries();", body)
        self.assertIn("}, [librariesVersion, refreshLibraries]);", body)
        # 原选择还在就保留；库被删掉就退回第一个。
        self.assertIn(
            'list.some((library) => library.id === current) ? current : (list[0]?.id ?? "")',
            body,
        )
        # 对外暴露，供页面的闸门兜底调用。
        self.assertIn("    refreshLibraries,", body)

    def test_discover_page_passes_version_and_refreshes_when_the_gate_opens(self) -> None:
        body = self.discover
        self.assertIn("librariesVersion?: number;", body)
        self.assertIn("librariesVersion = 0,", body)
        self.assertIn("useDiscoverZotero({ t, librariesVersion })", body)
        gate = _block_after(body, "if (!target) {", "      return;\n    }")
        self.assertIn("setLibraryGate(true);", gate)
        self.assertIn("void refreshLibraries();", gate)

    def test_acquire_page_refreshes_libraries_on_version_and_both_gates(self) -> None:
        body = self.acquire
        self.assertIn("librariesVersion?: number;", body)
        self.assertIn("librariesVersion = 0 } = props;", body)
        self.assertIn("}, [librariesVersion, loadLibraries]);", body)
        start_gate = _block_after(body, 'setLibraryGate("start");', "      return;\n    }")
        self.assertIn("void loadLibraries();", start_gate)
        import_gate = _block_after(body, 'setLibraryGate("import");', "      return;\n    }")
        self.assertIn("void loadLibraries();", import_gate)
        # effect 里一次 + 两种闸门各一次 + 流水线 done 帧一次。
        self.assertGreaterEqual(body.count("void loadLibraries();"), 4)


# --------------------------------------------------------------------------- #
# 3. 目标库闸门多库排版精修
# --------------------------------------------------------------------------- #


class LayoutPolishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.discover = read_page_source(PAGES / "DiscoverPage.tsx")
        cls.panel = _read(ACQUIRE / "ControlPanel.tsx")
        cls.css = _read(STYLES / "downloaders.css")

    def test_both_gates_use_head_and_list(self) -> None:
        for body, name in ((self.discover, "DiscoverPage"), (self.panel, "ControlPanel")):
            with self.subTest(where=name):
                self.assertIn('className="library-gate"', body)
                self.assertIn('role="alert"', body)
                self.assertIn('className="library-gate-head"', body)
                self.assertIn('className="library-gate-list"', body)
                self.assertIn('className="badge warn"', body)
                self.assertIn('t("先选目标文献库")', body)
                self.assertIn('t("取消")', body)
                # 取消按钮必须落在顶行 head 里，而不是混在库按钮列表里。
                head = body.split('className="library-gate-head"', 1)[1]
                head = head.split('className="library-gate-list"', 1)[0]
                self.assertIn('{t("取消")}', head)
                self.assertIn('className="btn tiny subtle"', head)

    def test_both_gates_map_libraries_inside_the_list(self) -> None:
        for body, name in ((self.discover, "DiscoverPage"), (self.panel, "ControlPanel")):
            with self.subTest(where=name):
                tail = body.split('className="library-gate-list"', 1)[1]
                self.assertIn("libraries.map((library) => (", tail)
                self.assertIn('className="btn tiny"', tail)
                self.assertIn("{library.name}", tail)

    def test_downloaders_css_defines_the_two_tier_gate(self) -> None:
        gate = _rule(self.css, ".library-gate")
        self.assertIn("display: flex;", gate)
        self.assertIn("flex-direction: column;", gate)
        self.assertIn("gap: 8px;", gate)
        self.assertIn("padding: 10px 12px;", gate)
        self.assertIn("border-radius: 6px;", gate)
        self.assertIn("color: var(--lm-warn-fg);", gate)
        self.assertIn("background: var(--lm-warn-bg);", gate)
        self.assertIn(
            "border: 1px solid color-mix(in srgb, var(--lm-warn-fg) 28%, transparent);",
            gate,
        )

        head = _rule(self.css, ".library-gate-head")
        self.assertIn("display: flex;", head)
        self.assertIn("align-items: center;", head)
        self.assertIn("gap: 8px;", head)
        self.assertIn("width: 100%;", head)

        items = _rule(self.css, ".library-gate-list")
        self.assertIn("display: flex;", items)
        self.assertIn("flex-wrap: wrap;", items)
        self.assertIn("align-items: center;", items)
        self.assertIn("gap: 6px;", items)
        self.assertIn("width: 100%;", items)
        self.assertIn("max-height: 112px;", items)
        self.assertIn("overflow-y: auto;", items)

        button = _rule(self.css, ".library-gate-list .btn.tiny")
        self.assertIn("white-space: nowrap;", button)

    def test_no_chinese_copy_was_changed(self) -> None:
        # Wave 52 只改排版，不动任何一句中文文案。
        for needle in (
            't("这批文献要下到哪个库？选好之后直接送入下载队列。")',
            't("这批文献要下到哪个库？选好之后直接开始下载。")',
            't("这批 PDF 要归档到哪个库？选好之后直接批量校验归档。")',
        ):
            self.assertTrue(needle in self.discover or needle in self.panel, needle)


# --------------------------------------------------------------------------- #
# 4. 红线自查
# --------------------------------------------------------------------------- #


class Wave52GovernanceTests(unittest.TestCase):
    def test_every_stylesheet_is_still_under_the_ceiling(self) -> None:
        for path in sorted(STYLES.glob("*.css")):
            with self.subTest(sheet=path.name):
                lines = _lines(path)
                self.assertLess(lines, CSS_CEILING, "%s 有 %d 行" % (path.name, lines))
        self.assertLess(_lines(STYLES / "fluent.css"), FLUENT_CEILING)

    def test_entry_shells_and_submodules_stay_under_the_wave50b_ceilings(self) -> None:
        for name, ceiling in ENTRY_CEILING.items():
            with self.subTest(page=name):
                lines = _lines(PAGES / name)
                self.assertLessEqual(lines, ceiling, "%s 有 %d 行，上限 %d" % (name, lines, ceiling))
        for subdir in PAGE_SUBDIRS:
            for path in sorted((PAGES / subdir).iterdir()):
                if path.suffix not in (".ts", ".tsx"):
                    continue
                with self.subTest(module="%s/%s" % (subdir, path.name)):
                    lines = _lines(path)
                    self.assertLessEqual(
                        lines, MODULE_CEILING,
                        "%s/%s 有 %d 行，上限 %d" % (subdir, path.name, lines, MODULE_CEILING),
                    )

    def test_this_test_file_imports_no_backend_and_no_personal_path(self) -> None:
        body = _read(Path(__file__).resolve())
        self.assertNotIn("import " + "lit" + "man", body)
        self.assertNotIn("from " + "lit" + "man", body)
        self.assertIsNone(re.search(r"""['"][A-Za-z]:\\""", body))
        self.assertNotIn("\\Us" + "ers\\", body)
        self.assertNotRegex(body, r'"[0-9a-f]{7,40}"')


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
