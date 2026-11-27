"""v1.0.1 UX: default portable root, 5-tab workbench, settings and help."""

from __future__ import annotations

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import textual  # noqa: F401
    HAS_TEXTUAL = True
except Exception:  # noqa: BLE001
    HAS_TEXTUAL = False

from litman import portable  # noqa: E402


class DefaultRoot(unittest.TestCase):
    def test_source_run_uses_repository_root(self):
        root = portable.default_portable_root()
        self.assertEqual(root, SOURCE)
        self.assertNotIn("AppData", str(root))
        self.assertNotIn("APPDATA", str(root))

    def test_frozen_run_uses_executable_directory(self):
        fake_exe = Path(tempfile.gettempdir()) / "LiteratureManager" / "LiteratureManager.exe"
        with mock.patch.object(sys, "frozen", True, create=True), \
                mock.patch.object(sys, "executable", str(fake_exe)):
            root = portable.default_portable_root()
        self.assertEqual(root, fake_exe.parent)
        self.assertEqual(root.name, "LiteratureManager")

    def test_launcher_falls_back_to_default(self):
        from litman.tui import launcher

        captured = {}

        def fake_app(root):
            captured["root"] = root

            class _Stub:
                def run(self):
                    return None
            return _Stub()

        original = launcher.textual_available
        launcher.textual_available = lambda: True
        try:
            with mock.patch("litman.tui.app.LitmanApp", side_effect=fake_app):
                code = launcher.run(None, stream=io.StringIO())
        finally:
            launcher.textual_available = original
        self.assertEqual(code, 0)
        self.assertEqual(captured["root"], str(portable.default_portable_root()))


@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class WorkbenchFiveTabs(unittest.IsolatedAsyncioTestCase):
    async def test_tabs_mount_and_switch(self):
        from textual.widgets import TabbedContent
        from litman.tui.app import TABS, LitmanApp

        with tempfile.TemporaryDirectory() as tmp:
            app = LitmanApp(Path(tmp) / "portable")
            async with app.run_test() as pilot:
                await pilot.pause()
                self.assertIsNone(app.startup_error, app.startup_error)
                self.assertEqual(len(TABS), 5)

                tabs = app.query_one(TabbedContent)
                for key, expected in zip("12345", TABS):
                    await pilot.press(key)
                    await pilot.pause()
                    self.assertEqual(tabs.active, expected, "key %s" % key)
                await pilot.press("q")
            self.assertIsNone(app.database)

    async def test_switch_root_releases_lock_and_initialises(self):
        from litman.tui.app import LitmanApp

        with tempfile.TemporaryDirectory() as tmp:
            first = Path(tmp) / "first"
            second = Path(tmp) / "second"
            app = LitmanApp(first)
            async with app.run_test() as pilot:
                await pilot.pause()
                self.assertTrue((first / "config").is_dir())
                self.assertTrue((first / "data" / ".litman.lock").exists())

                ok, message = app.switch_portable_root(str(second))
                await pilot.pause()
                self.assertTrue(ok, message)
                self.assertFalse((first / "data" / ".litman.lock").exists(),
                                 "old lock must be released")
                for name in ("config", "data", "cache", "logs", "reports", "backups", "temp"):
                    self.assertTrue((second / name).is_dir(), name)
                self.assertIsNotNone(app.database)
                await pilot.press("q")

    async def test_settings_register_library_and_save(self):
        from textual.widgets import Input
        from litman.portable import PortableConfig
        from litman.tui.app import LitmanApp

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "portable"
            library = Path(tmp) / "books"
            library.mkdir()
            (library / "demo.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")

            app = LitmanApp(root)
            async with app.run_test() as pilot:
                await pilot.pause()
                ok, message = app.register_library("main", "主库", str(library))
                await pilot.pause()
                self.assertTrue(ok, message)
                self.assertEqual(len(app.database.list_libraries()), 1)

                view = app.query_one("#pane-settings-view")
                view.query_one("#temp-max-input", Input).value = "64"
                view.query_one("#temp-age-input", Input).value = "3"
                view.query_one("#single-max-input", Input).value = ""
                view.query_one("#legacy-hours-input", Input).value = "12"
                view.query_one("#source-order-input", Input).value = "openalex, europepmc"
                ok, message = view.apply_settings()
                await pilot.pause()
                self.assertTrue(ok, message)

                payload = json.loads((root / "config" / "settings.json").read_text(encoding="utf-8"))
                self.assertEqual(payload["temp_max_bytes"], 64 * 1024 * 1024)
                self.assertEqual(payload["temp_max_age_days"], 3)
                self.assertIsNone(payload["temp_single_file_max_bytes"])
                self.assertEqual(payload["legacy_part_max_age_hours"], 12)
                self.assertEqual(payload["source_order"], ["openalex", "europepmc"])
                for key in payload:
                    self.assertNotIn("key", key.lower().replace("temp_max_bytes", ""))
                    self.assertNotIn("secret", key.lower())

                explorer = app.query_one("#pane-explorer")
                self.assertEqual(Path(explorer.library_path), library)
                await pilot.press("q")

    async def test_help_contains_quick_start(self):
        from textual.widgets import Static
        from litman.tui.app import LitmanApp

        with tempfile.TemporaryDirectory() as tmp:
            app = LitmanApp(Path(tmp) / "portable")
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("5")
                await pilot.pause()
                widget = app.query_one("#help-text", Static)
                body = str(getattr(widget, "content", "")) + str(widget.render())
                from litman.tui.help_view import HELP_TEXT
                self.assertIn("零基础 5 步上手", HELP_TEXT)
                for section in ("零基础 5 步上手", "快捷键", "1  工作台", "5  帮助",
                                "plan", "approve", "apply", "环境变量"):
                    self.assertIn(section, body, section)
                await pilot.press("q")

    async def test_unwritable_root_reports_instead_of_crashing(self):
        from litman.tui.app import LitmanApp

        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocked"
            blocker.write_text("not a directory", encoding="utf-8")
            app = LitmanApp(blocker)
            async with app.run_test() as pilot:
                await pilot.pause()
                self.assertIsNotNone(app.startup_error)
                self.assertIn("E_PORTABLE", app.startup_error)
                await pilot.press("q")


if __name__ == "__main__":
    unittest.main()
