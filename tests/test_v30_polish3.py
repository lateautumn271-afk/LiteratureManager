"""V3.0 打磨第三轮：PTY 空闲心跳不再误判断连 + 前端慢操作进度与网格布局。

覆盖两件事，全部不联网、不起真实 PTY、不起真实浏览器：

1. **PTY 存活判定**（``src/litman/server/pty_manager.py``）
   pywinpty 在 ConPTY 空闲时向内部 socket 发 ``b"0011Ignore"`` 心跳帧，并在
   ``read()`` 返回前把它剥掉，于是**空闲**的伪控制台会返回空字符串 ``""``。
   旧实现用 ``if not chunk: break`` 把第一次空闲当成进程退出，WebSocket 被关，
   CodeBuddy 标签页在还活着的时候显示「[进程已退出]」。

   本文件钉住新的语义：空块只在 ``isalive()`` 为假时才结束 pump；粘包里残留的
   心跳标记被剥离且不污染真实输出；终止哨兵只在 ``EOFError`` / 进程真的死亡后
   发出。

2. **前端契约**（``ui/src``）
   ``ActivityBar``（不确定进度条 + 阶段文案 + 实时计时）在四个慢操作页面接入；
   ``ModuleGrid``（12 列整数网格 + 预设 + 拖拽换位 + 缩放 + 版本化持久化）在
   四个页面接入；窄容器降级仍在；审批弹窗与右键菜单仍走 portal。
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from tests.ui_source import read_page_source  # noqa: E402

from tests.style_source import read_stylesheet  # noqa: E402

from litman.server.pty_manager import (  # noqa: E402
    HEARTBEAT,
    TerminalSession,
    _strip_heartbeat,
)

UI = REPO / "ui" / "src"


# --------------------------------------------------------------------------- #
# 1. 心跳帧与存活判定
# --------------------------------------------------------------------------- #


class HeartbeatProcess:
    """Just enough of ``winpty.PtyProcess`` to exercise the reader thread.

    ``read`` mirrors what pywinpty actually does: an idle ConPTY yields ``""``
    (the heartbeat frame is consumed one layer below), and only a dead child
    raises ``EOFError``.
    """

    def __init__(self, *, idle: int = 0, payload="", glued=None, exitstatus: int = 0) -> None:
        self.idle = idle
        self.payload = payload
        self.glued = list(glued or [])
        self.exitstatus = exitstatus
        self.alive = True
        self.reads = 0
        self.dead = threading.Event()

    def read(self, size=None):  # noqa: ARG002 - pywinpty signature
        self.reads += 1
        if self.glued:
            return self.glued.pop(0)
        if self.idle > 0:
            self.idle -= 1
            return ""
        if self.payload:
            chunk, self.payload = self.payload, ""
            return chunk
        if self.dead.wait(10.0):
            self.alive = False
            raise EOFError("ConPTY closed")
        raise EOFError("timed out waiting for the test")

    def isalive(self):
        return self.alive


class HeartbeatStripping(unittest.TestCase):
    def test_plain_heartbeat_becomes_empty(self):
        self.assertEqual(_strip_heartbeat(HEARTBEAT), "")

    def test_heartbeat_glued_to_real_output_is_removed_only(self):
        self.assertEqual(_strip_heartbeat("a" + HEARTBEAT + "b"), "ab")
        self.assertEqual(_strip_heartbeat(HEARTBEAT + HEARTBEAT), "")

    def test_normal_output_is_untouched(self):
        self.assertEqual(_strip_heartbeat("$ codebuddy\r\n"), "$ codebuddy\r\n")
        self.assertEqual(_strip_heartbeat(""), "")


class IdleHeartbeatKeepsTheSessionAlive(unittest.IsolatedAsyncioTestCase):
    """The regression that showed "[进程已退出]" on a live CodeBuddy tab."""

    async def asyncSetUp(self) -> None:
        self.sessions: list[TerminalSession] = []

    async def asyncTearDown(self) -> None:
        for session in self.sessions:
            dead = getattr(session.process, "dead", None)
            if dead is not None:
                dead.set()

    def _session(self, process) -> tuple[TerminalSession, asyncio.Queue]:
        session = TerminalSession(
            "tab", "powershell", "测试", process, asyncio.get_running_loop()
        )
        self.sessions.append(session)
        return session, session.subscribe()

    async def test_empty_reads_do_not_end_the_session(self):
        process = HeartbeatProcess(idle=8, payload="ready\n", exitstatus=0)
        session, queue = self._session(process)

        chunk = await asyncio.wait_for(queue.get(), 5.0)
        self.assertEqual(chunk, "ready\n")
        self.assertGreaterEqual(process.reads, 9, "空块必须把 pump 留在循环里")
        self.assertFalse(session.closed, "空闲心跳不得判定会话退出")
        self.assertIsNone(session.exit_code)

    async def test_the_sentinel_only_arrives_after_a_real_eof(self):
        process = HeartbeatProcess(idle=4, payload="hi", exitstatus=7)
        session, queue = self._session(process)

        self.assertEqual(await asyncio.wait_for(queue.get(), 5.0), "hi")
        self.assertFalse(session.closed)

        process.dead.set()
        self.assertIsNone(await asyncio.wait_for(queue.get(), 5.0))
        self.assertTrue(session.closed)
        self.assertEqual(session.exit_code, 7, "退出码必须来自真实退出")

    async def test_a_leaked_heartbeat_frame_is_not_output(self):
        process = HeartbeatProcess(glued=[HEARTBEAT, HEARTBEAT + "B", "C"])
        session, queue = self._session(process)

        self.assertEqual(await asyncio.wait_for(queue.get(), 5.0), "B")
        self.assertEqual(await asyncio.wait_for(queue.get(), 5.0), "C")
        self.assertNotIn(HEARTBEAT, session.snapshot())
        self.assertEqual(session.snapshot(), "BC")
        self.assertFalse(session.closed)

    async def test_a_dead_process_ends_the_pump_without_spinning(self):
        class DeadProcess:
            exitstatus = 0

            def __init__(self) -> None:
                self.reads = 0

            def read(self, size=None):  # noqa: ARG002 - pywinpty signature
                self.reads += 1
                return ""

            def isalive(self):
                return False

        process = DeadProcess()
        session = TerminalSession(
            "tab", "powershell", "测试", process, asyncio.get_running_loop()
        )
        for _ in range(500):
            if session.closed:
                break
            await asyncio.sleep(0.01)
        self.assertTrue(session.closed, "进程已死时必须结束 pump")
        self.assertLess(process.reads, 50, "空块 + 已死必须立刻退出，不能空转")

    async def test_a_read_error_still_closes_the_session(self):
        class BrokenProcess:
            exitstatus = 1

            def read(self, size=None):  # noqa: ARG002 - pywinpty signature
                raise OSError("pseudoconsole vanished")

            def isalive(self):
                return False

        session, queue = self._session(BrokenProcess())
        self.assertIsNone(await asyncio.wait_for(queue.get(), 5.0))
        self.assertTrue(session.closed)


# --------------------------------------------------------------------------- #
# 2. 前端契约
# --------------------------------------------------------------------------- #


class ActivityBarContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bar = (UI / "components" / "ActivityBar.tsx").read_text(encoding="utf-8")
        cls.css = read_stylesheet(UI / "styles" / "app.css")

    def test_it_is_an_announced_indeterminate_bar(self):
        self.assertIn('role="status"', self.bar)
        self.assertIn('aria-live="polite"', self.bar)
        self.assertIn("activity-thumb", self.bar)

    def test_it_shows_text_and_a_running_clock(self):
        self.assertIn("padStart(2, \"0\")", self.bar)
        self.assertIn("window.setInterval", self.bar)
        self.assertIn("window.clearInterval", self.bar)
        self.assertIn("stepKey", self.bar)

    def test_the_css_animates_and_respects_reduced_motion(self):
        self.assertIn("@keyframes activity-slide", self.css)
        start = self.css.index("@keyframes activity-slide")
        self.assertIn("prefers-reduced-motion", self.css[start:])

    def test_every_slow_page_mounts_it(self):
        for page in ("DiscoverPage", "AcquirePage", "LibraryPage", "ReviewReportsPage"):
            source = read_page_source(UI / "pages" / f"{page}.tsx")
            self.assertTrue('from "../components/ActivityBar"' in source, page)
            self.assertTrue("<ActivityBar" in source, page)


class ModuleGridContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.grid = (UI / "components" / "ModuleGrid.tsx").read_text(encoding="utf-8")
        cls.css = read_stylesheet(UI / "styles" / "app.css")
        cls.package = json.loads((REPO / "ui" / "package.json").read_text(encoding="utf-8"))

    def test_it_is_a_twelve_column_integer_grid(self):
        self.assertIn("const COLS = 12;", self.grid)
        start = self.css.index(".grid-body {")
        block = self.css[start:self.css.index("}", start)]
        self.assertIn("repeat(12, minmax(0, 1fr))", block)

    def test_layouts_are_versioned_and_sanitised(self):
        self.assertIn('STORAGE_PREFIX = "lm.grid."', self.grid)
        self.assertIn("export function storageKey", self.grid)
        self.assertIn("export function sanitizeLayout", self.grid)
        self.assertIn("candidate.version !== 1", self.grid)
        self.assertIn("clampSpan", self.grid)

    def test_modules_can_be_moved_and_resized_but_never_removed(self):
        self.assertIn("const swap =", self.grid)
        self.assertIn("const beginResize =", self.grid)
        self.assertIn("grid-resize", self.grid)
        self.assertIn("grid-size", self.grid)
        self.assertNotIn("removeModule", self.grid)
        self.assertNotIn("delete", self.grid.lower())

    def test_a_new_module_is_appended_instead_of_wiping_the_layout(self):
        self.assertIn("for (const module of modules) if (!order.includes(module.id))", self.grid)

    def test_no_drag_library_was_added(self):
        deps = {**self.package.get("dependencies", {}), **self.package.get("devDependencies", {})}
        for banned in ("react-dnd", "react-grid-layout", "react-rnd", "@dnd-kit/core",
                       "gridstack", "muuri", "interactjs"):
            self.assertNotIn(banned, deps, banned)

    def test_grid_pages_declare_three_presets(self):
        for page in ("DiscoverPage", "AcquirePage", "LibraryPage", "ReviewReportsPage"):
            source = read_page_source(UI / "pages" / f"{page}.tsx")
            self.assertTrue('from "../components/ModuleGrid"' in source, page)
            if page == "LibraryPage":
                self.assertIn("page={mode", source)
            else:
                self.assertTrue('page="' in source, page)
            presets = re.search(r"const PRESETS: GridPreset\[\] = \[(.*?)\n\];", source, re.S)
            self.assertIsNotNone(presets, page)
            self.assertEqual(presets.group(1).count('id: "'), 3, page)

    def test_narrow_containers_collapse_the_grid(self):
        start = self.css.index("@container (max-width: 860px)")
        block = self.css[start:]
        self.assertIn(".grid-cell {", block)
        self.assertIn("grid-column: 1 / -1 !important;", block)


class PortalContract(unittest.TestCase):
    """``.content`` is a query container, i.e. a containing block for fixed kids."""

    def test_overlays_still_render_into_the_body(self):
        library = read_page_source(UI / "pages" / "LibraryPage.tsx")
        self.assertIn("createPortal(", library)
        self.assertIn("document.body", library)
        self.assertIn("<ContextMenu", library)

        css = read_stylesheet(UI / "styles" / "app.css")
        start = css.index(".content {")
        self.assertIn("container-type: inline-size", css[start:css.index("}", start)])

    def test_the_review_page_adds_no_request_for_its_summary(self):
        review = (UI / "pages" / "ReviewReportsPage.tsx").read_text(encoding="utf-8")
        self.assertTrue("counts.by_state" in review, "摘要卡必须复用已有 counts")
        self.assertTrue("counts.by_stage" in review, "阶段分布也必须复用已有 counts")
        self.assertTrue("/api/review/" not in review or "/api/review/items" in review)
        self.assertNotIn("/api/review/summary", review)


if __name__ == "__main__":
    unittest.main()
