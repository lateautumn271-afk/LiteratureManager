"""M1B TUI smoke: headless mount, tab switching, ordered exit, missing-textual path.

v2.0 起工作台是 6 页签（引文 / 获取 / 文献库 / 待核实 / 设置 / 帮助），这里只守
"外壳"这一层：能不能挂载、数字键能不能切、`q` 退出后锁有没有放。
"""

import io
from pathlib import Path
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:  # textual is an optional extra; the smoke test self-skips when absent
    import textual  # noqa: F401
    HAS_TEXTUAL = True
except Exception:  # noqa: BLE001
    HAS_TEXTUAL = False

from litman.tui import launcher  # noqa: E402


class LauncherFallback(unittest.TestCase):
    def test_missing_textual_is_reported_not_raised(self):
        original = launcher.textual_available
        launcher.textual_available = lambda: False
        stream = io.StringIO()
        try:
            code = launcher.run(None, stream=stream)
        finally:
            launcher.textual_available = original
        self.assertEqual(code, launcher.EXIT_TUI_MISSING)
        text = stream.getvalue()
        self.assertIn("textual", text.lower())
        self.assertIn("pip install", text)


@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class WorkbenchSmoke(unittest.IsolatedAsyncioTestCase):
    async def test_mount_switch_and_exit(self):
        from litman.tui.app import TABS, LitmanApp
        from textual.widgets import TabbedContent

        with tempfile.TemporaryDirectory() as tmp:
            app = LitmanApp(Path(tmp))
            async with app.run_test() as pilot:
                await pilot.pause()
                self.assertIsNone(app.startup_error, app.startup_error)

                tabs = app.query_one(TabbedContent)
                self.assertEqual(tabs.active, TABS[0])

                await pilot.press("2")
                await pilot.pause()
                self.assertEqual(tabs.active, TABS[1])

                await pilot.press("3")
                await pilot.pause()
                self.assertEqual(tabs.active, TABS[2])

                app.action_tab(TABS[0])
                await pilot.pause()
                self.assertEqual(tabs.active, TABS[0])

                await pilot.press("q")
            self.assertIsNone(app.database, "database must be closed on unmount")

    async def test_tab_ids_are_stable(self):
        from litman.tui.app import TABS

        self.assertEqual(
            TABS,
            ("pane-discover", "pane-acquire", "pane-library", "pane-review",
             "pane-settings", "pane-help"))
        self.assertEqual(len(set(TABS)), 6, "页签 ID 必须唯一")


if __name__ == "__main__":
    unittest.main()
