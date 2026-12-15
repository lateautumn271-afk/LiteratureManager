"""V3.0 实机体验打磨（第二轮）与两个 Stage-3 实机 Bug 的离线验收。

覆盖五件事，全部不联网、不起真实浏览器、不起真实 PTY：

1. 路径输入的引号/空白/``file://`` 清洗，失败时只给稳定错误码；
2. Chrome 启动：``CREATE_NO_WINDOW``（绝不 ``DETACHED_PROCESS``）、``-Port``
   透传、``Preferences`` 预置、无脚本时的 Chrome/Edge 兜底、端口就绪探测；
3. 终端写入门控：``wait_ready`` / ``submit`` / ``E_PTY_CLOSED``，且旧的
   ``{data}`` 单字段写入保持原样；
4. 前端契约：自适应布局的 container query、右键菜单、分裂按钮、一键补齐的
   失败中止；
5. ``TerminalSession.write`` 在会话已退出时不再静默吞掉输入。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))
from tests.ui_source import read_page_source  # noqa: E402

from tests.style_source import read_stylesheet  # noqa: E402

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402
from litman.server import pipeline_manager as pm  # noqa: E402
from litman.server import stage3_bridge as sb  # noqa: E402
from litman.server.pty_manager import TerminalError, TerminalSession  # noqa: E402

UI = REPO / "ui" / "src"


# --------------------------------------------------------------------------- #
# 1. 发现页的路径输入
# --------------------------------------------------------------------------- #


class PathInputCleaning(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.pdf = self.root / "In Situ 观测.pdf"
        self.pdf.write_bytes(b"%PDF-1.4\n0\n%%EOF\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _prepare(self, payload: dict):
        return pm._prepare_json_input(payload, self.root)

    def test_double_quotes_from_copy_as_path_are_removed(self):
        staged, name, _options, disposable = self._prepare(
            {"file_path": '"%s"' % self.pdf})
        self.assertEqual(staged, self.pdf.resolve())
        self.assertEqual(name, self.pdf.name)
        self.assertFalse(disposable, "an existing file is never deleted")

    def test_single_quotes_and_padding_are_removed(self):
        staged, _name, _options, _disposable = self._prepare(
            {"file_path": "   '%s'  " % self.pdf})
        self.assertEqual(staged, self.pdf.resolve())

    def test_repeated_quotes_are_peeled_only_from_the_edges(self):
        cleaned = pm._clean_path_input('""%s""' % self.pdf)
        self.assertEqual(cleaned, str(self.pdf))

    def test_inner_quotes_survive(self):
        cleaned = pm._clean_path_input('"C:\\a "b" c.pdf"')
        self.assertEqual(cleaned, 'C:\\a "b" c.pdf')

    def test_zero_width_characters_are_dropped(self):
        cleaned = pm._clean_path_input("\u200b%s\ufeff" % self.pdf)
        self.assertEqual(cleaned, str(self.pdf))

    def test_file_uri_is_understood(self):
        cleaned = pm._clean_path_input(self.pdf.as_uri())
        self.assertEqual(Path(cleaned).resolve(), self.pdf.resolve())

    def test_quotes_only_counts_as_no_input(self):
        with self.assertRaises(pm.PipelineInputError) as caught:
            self._prepare({"file_path": '""'})
        self.assertEqual(caught.exception.code, "E_DISCOVER_NO_INPUT")

    def test_missing_file_reports_the_stable_path_code(self):
        with self.assertRaises(pm.PipelineInputError) as caught:
            self._prepare({"file_path": str(self.root / "nope.pdf")})
        self.assertEqual(caught.exception.code, "E_DISCOVER_PATH")

    def test_pasted_text_still_wins_over_a_path(self):
        staged, name, _options, disposable = self._prepare(
            {"text": "10.1234/alpha", "file_path": str(self.pdf)})
        self.assertTrue(disposable)
        self.assertEqual(name, "粘贴文本")
        self.assertTrue(staged.is_file())


# --------------------------------------------------------------------------- #
# 2. Chrome 启动
# --------------------------------------------------------------------------- #


class ChromeFlagsAndProfile(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.campus = Path(self._tmp.name)
        self.profile = self.campus / "chrome-profile"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @unittest.skipUnless(sys.platform == "win32", "Windows-only process flags")
    def test_console_is_hidden_without_detaching(self):
        flags = sb._windows_creation_flags()
        self.assertTrue(flags & subprocess.CREATE_NO_WINDOW)
        self.assertTrue(flags & subprocess.CREATE_NEW_PROCESS_GROUP)
        self.assertFalse(
            flags & getattr(subprocess, "DETACHED_PROCESS", 0x8),
            "PowerShell 5.1 exits 0 without running a line under DETACHED_PROCESS",
        )

    def test_profile_downloads_pdfs_into_staging(self):
        prefs = sb.prepare_profile(self.profile, self.campus / "staging_browser")
        self.assertIsNotNone(prefs)
        payload = json.loads(Path(prefs).read_text(encoding="utf-8"))
        self.assertEqual(payload["download"]["default_directory"],
                         str(self.campus / "staging_browser"))
        self.assertFalse(payload["download"]["prompt_for_download"])
        self.assertTrue(payload["plugins"]["always_open_pdf_externally"])
        self.assertEqual(payload["savefile"]["default_directory"],
                         str(self.campus / "staging_browser"))

    def test_existing_preferences_are_merged_not_replaced(self):
        target = self.profile / "Default"
        target.mkdir(parents=True)
        (target / "Preferences").write_text(
            json.dumps({"download": {"default_directory": "D:/old"},
                        "profile": {"exit_type": "Crashed"},
                        "intl": {"accept_languages": "zh-CN"}}),
            encoding="utf-8")
        sb.prepare_profile(self.profile, self.campus / "staging_browser")
        payload = json.loads((target / "Preferences").read_text(encoding="utf-8"))
        self.assertEqual(payload["download"]["default_directory"],
                         str(self.campus / "staging_browser"))
        self.assertEqual(payload["intl"]["accept_languages"], "zh-CN")
        self.assertEqual(payload["profile"]["exit_type"], "Normal")

    def test_a_corrupt_profile_is_rebuilt_instead_of_crashing(self):
        target = self.profile / "Default"
        target.mkdir(parents=True)
        (target / "Preferences").write_text("{not json", encoding="utf-8")
        prefs = sb.prepare_profile(self.profile, self.campus / "staging_browser")
        payload = json.loads(Path(prefs).read_text(encoding="utf-8"))
        self.assertFalse(payload["download"]["prompt_for_download"])

    def test_a_non_dict_section_is_repaired(self):
        target = self.profile / "Default"
        target.mkdir(parents=True)
        (target / "Preferences").write_text(
            json.dumps({"download": "oops", "plugins": [1, 2]}), encoding="utf-8")
        sb.prepare_profile(self.profile, self.campus / "staging_browser")
        payload = json.loads((target / "Preferences").read_text(encoding="utf-8"))
        self.assertIsInstance(payload["download"], dict)
        self.assertTrue(payload["plugins"]["always_open_pdf_externally"])


class ChromeResolution(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.exe = self.base / "Edge" / "msedge.exe"
        self.exe.parent.mkdir(parents=True)
        self.exe.write_bytes(b"MZ")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_standard_directories_are_probed(self):
        with mock.patch.object(sb, "_app_paths_executable", return_value=None), \
                mock.patch.object(sb, "BROWSER_CANDIDATES",
                                  (("edge", "msedge.exe", "Edge/msedge.exe"),)), \
                mock.patch.dict("os.environ", {"ProgramFiles": str(self.base)}):
            found = sb.resolve_browser()
        self.assertIsNotNone(found)
        self.assertEqual(found[0], "edge")
        self.assertEqual(found[1], self.exe)

    def test_app_paths_wins_over_the_standard_directory(self):
        other = self.base / "Chrome" / "chrome.exe"
        other.parent.mkdir(parents=True)
        other.write_bytes(b"MZ")
        with mock.patch.object(sb, "_app_paths_executable", return_value=other), \
                mock.patch.object(sb, "BROWSER_CANDIDATES",
                                  (("chrome", "chrome.exe", "Chrome/chrome.exe"),)), \
                mock.patch.dict("os.environ", {"ProgramFiles": str(self.base)}):
            found = sb.resolve_browser()
        self.assertEqual(found, ("chrome", other))

    def test_nothing_installed_returns_none(self):
        with mock.patch.object(sb, "_app_paths_executable", return_value=None), \
                mock.patch.object(sb, "BROWSER_CANDIDATES", ()), \
                mock.patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(sb.resolve_browser())


class FakeProcess:
    def __init__(self, returncode=None) -> None:
        self.returncode = returncode
        self.pid = 4242

    def poll(self):
        return self.returncode


class _ChromeCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        paths = init_portable_root(self.root)
        self.campus = base / "campus-lit"
        self.campus.mkdir()
        save_config(paths, PortableConfig(campus_lit_dir=str(self.campus),
                                          campus_chrome_port=9333))
        self.launches: list = []
        self.up = False
        self.bridge = sb.Stage3Bridge(
            self.root,
            chrome_probe=lambda port: self.up,
            chrome_launcher=self._launch,
            ready_timeout=0.4)
        app = web.Application()
        app.router.add_post("/api/stage3/launch-chrome", self.bridge.launch_chrome)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmp.cleanup()

    def _launch(self, plan):
        self.launches.append(plan)
        return None

    def _launch_and_open(self, plan):
        """The real flow: the port only answers *after* the process starts."""
        self.launches.append(plan)
        self.up = True
        return None

    def _status(self) -> dict:
        return self.bridge._status()


class ChromeLaunchHandler(_ChromeCase):
    async def test_an_open_port_short_circuits(self):
        self.up = True
        response = await self.client.post("/api/stage3/launch-chrome", json={})
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["already_running"])
        self.assertEqual(self.launches, [], "must not spawn a second browser")

    async def test_missing_browser_is_a_400(self):
        with mock.patch.object(sb, "resolve_browser", return_value=None):
            response = await self.client.post("/api/stage3/launch-chrome", json={})
            body = await response.json()
        self.assertEqual(response.status, 400, body)
        self.assertEqual(body["error"], "E_CHROME_NO_BROWSER")
        self.assertEqual(self.launches, [])

    async def test_the_campus_script_wins_and_receives_the_port(self):
        script = self.campus / "start-campus-chrome.ps1"
        script.write_text("# local launcher\n", encoding="utf-8")
        self.bridge.launch = self._launch_and_open
        response = await self.client.post("/api/stage3/launch-chrome", json={})
        body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(body["mode"], "script")
        plan = self.launches[0]
        self.assertEqual(plan.script, script)
        self.assertEqual(plan.port, 9333)

    async def test_builtin_fallback_uses_the_resolved_browser(self):
        executable = Path(self._tmp.name) / "chrome.exe"
        executable.write_bytes(b"MZ")
        self.bridge.launch = self._launch_and_open
        with mock.patch.object(sb, "resolve_browser",
                               return_value=("chrome", executable)):
            response = await self.client.post("/api/stage3/launch-chrome", json={})
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertEqual(body["mode"], "builtin")
        self.assertEqual(self.launches[0].browser, executable)
        self.assertTrue((self.campus / "chrome-profile").is_dir())

    async def test_a_silent_port_never_reports_success(self):
        script = self.campus / "start-campus-chrome.ps1"
        script.write_text("# local launcher\n", encoding="utf-8")
        response = await self.client.post("/api/stage3/launch-chrome", json={})
        body = await response.json()
        self.assertEqual(response.status, 500, body)
        self.assertEqual(body["error"], "E_CHROME_NOT_READY")
        self.assertIn("9333", body["detail"])

    async def test_a_nonzero_exit_carries_the_log_tail(self):
        script = self.campus / "start-campus-chrome.ps1"
        script.write_text("# local launcher\n", encoding="utf-8")
        log = self.campus / "chrome-launch.log"
        log.write_text("cannot find chrome\n", encoding="utf-8")

        def _launch(plan):
            self.launches.append(plan)
            return sb.LaunchHandle(process=FakeProcess(returncode=2), log_path=log)

        self.bridge.launch = _launch
        response = await self.client.post("/api/stage3/launch-chrome", json={})
        body = await response.json()
        self.assertEqual(response.status, 500, body)
        self.assertEqual(body["error"], "E_CHROME_LAUNCH")
        self.assertIn("cannot find chrome", body["detail"])

    async def test_a_launcher_that_cannot_spawn_reports_it(self):
        script = self.campus / "start-campus-chrome.ps1"
        script.write_text("# local launcher\n", encoding="utf-8")

        def _launch(plan):
            raise sb.ChromeLaunchError("E_CHROME_LAUNCH", "powershell.exe 不存在")

        self.bridge.launch = _launch
        response = await self.client.post("/api/stage3/launch-chrome", json={})
        body = await response.json()
        self.assertEqual(response.status, 500, body)
        self.assertEqual(body["error"], "E_CHROME_LAUNCH")


# --------------------------------------------------------------------------- #
# 3. 终端写入门控
# --------------------------------------------------------------------------- #


class FakeSession:
    def __init__(self, text: str = "", closed: bool = False) -> None:
        self.text = text
        self.closed = closed
        self.writes: list = []

    def snapshot(self) -> str:
        return self.text

    def write(self, data: str) -> None:
        if self.closed:
            raise TerminalError("E_PTY_CLOSED", "gone")
        self.writes.append(data)


class FakeTerminalManager:
    def __init__(self, sessions: dict) -> None:
        self.sessions = sessions

    def get(self, sid: str):
        return self.sessions.get(sid)

    def write(self, sid: str, data: str) -> None:
        session = self.sessions.get(sid)
        if session is None:
            raise TerminalError("E_PTY_UNKNOWN", sid)
        session.write(data)


class TerminalGate(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        init_portable_root(self.root)
        self.sessions: dict = {}
        self.manager = FakeTerminalManager(self.sessions)
        self.bridge = sb.Stage3Bridge(self.root, terminal_manager=self.manager,
                                      terminal_ready_timeout=0.6, submit_delay=0.01)
        app = web.Application()
        app.router.add_post("/api/terminal/sessions/{sid}/input",
                            self.bridge.terminal_input)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmp.cleanup()

    async def _post(self, sid: str, payload: dict):
        response = await self.client.post("/api/terminal/sessions/%s/input" % sid,
                                          json=payload)
        return response, await response.json()

    async def test_the_legacy_payload_still_writes_verbatim(self):
        session = FakeSession()
        self.sessions["tab"] = session
        response, body = await self._post("tab", {"data": "ls\r"})
        self.assertEqual(response.status, 200, body)
        self.assertEqual(session.writes, ["ls\r"])
        self.assertNotIn("ready", body)

    async def test_submit_sends_the_text_then_a_bare_enter(self):
        session = FakeSession()
        self.sessions["tab"] = session
        response, body = await self._post("tab", {"data": "帮我补齐\n", "submit": True})
        self.assertEqual(response.status, 200, body)
        self.assertEqual(session.writes, ["帮我补齐", "\r"])
        self.assertTrue(body["submitted"])

    async def test_wait_ready_confirms_the_prompt_before_writing(self):
        session = FakeSession("\x1b[32mPS C:\\Users\\me>\x1b[0m ")
        self.sessions["tab"] = session
        response, body = await self._post(
            "tab", {"data": "dir", "wait_ready": True, "submit": True})
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["ready"])
        self.assertGreaterEqual(body["ready_waited_ms"], 0)
        self.assertEqual(session.writes, ["dir", "\r"])

    async def test_an_unfamiliar_banner_times_out_but_still_writes(self):
        session = FakeSession("正在初始化…")
        self.sessions["tab"] = session
        response, body = await self._post(
            "tab", {"data": "dir", "wait_ready": True, "submit": True,
                    "ready_timeout": 0.2})
        self.assertEqual(response.status, 200, body)
        self.assertFalse(body["ready"])
        self.assertEqual(session.writes, ["dir", "\r"],
                         "a different banner must not swallow the prompt")

    async def test_a_closed_tab_is_a_conflict_not_a_silent_success(self):
        self.sessions["tab"] = FakeSession(closed=True)
        response, body = await self._post(
            "tab", {"data": "dir", "wait_ready": True, "submit": True})
        self.assertEqual(response.status, 409, body)
        self.assertEqual(body["error"], "E_PTY_CLOSED")
        self.assertEqual(self.sessions["tab"].writes, [])

    async def test_an_unknown_tab_is_a_404(self):
        response, body = await self._post("ghost", {"data": "x", "submit": True})
        self.assertEqual(response.status, 404, body)
        self.assertEqual(body["error"], "E_PTY_UNKNOWN")

    async def test_the_size_guard_still_applies(self):
        self.sessions["tab"] = FakeSession()
        response, body = await self._post(
            "tab", {"data": "x" * (sb.MAX_TERMINAL_INPUT + 1), "submit": True})
        self.assertEqual(response.status, 400, body)
        self.assertEqual(body["error"], "E_INPUT_TOO_LARGE")


class ClosedSessionWrite(unittest.TestCase):
    def test_write_on_an_exited_session_raises(self):
        session = object.__new__(TerminalSession)
        session.closed = True
        session.process = mock.Mock()
        with self.assertRaises(TerminalError) as caught:
            session.write("hello")
        self.assertEqual(caught.exception.code, "E_PTY_CLOSED")
        session.process.write.assert_not_called()


# --------------------------------------------------------------------------- #
# 4. 前端契约
# --------------------------------------------------------------------------- #


class FrontendContracts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.css = read_stylesheet(UI / "styles" / "app.css")
        cls.discover = (UI / "pages" / "DiscoverPage.tsx").read_text(encoding="utf-8")
        cls.library = read_page_source(UI / "pages" / "LibraryPage.tsx")
        cls.acquire = read_page_source(UI / "pages" / "AcquirePage.tsx")
        cls.dock = (UI / "components" / "TerminalDock.tsx").read_text(encoding="utf-8")
        cls.menu = (UI / "components" / "ContextMenu.tsx").read_text(encoding="utf-8")

    def test_the_page_no_longer_has_a_fixed_width(self):
        self.assertNotIn("max-width: 1080px", self.css)

    def test_both_scroll_areas_are_container_query_contexts(self):
        for selector in (".content {", ".settings-content {"):
            start = self.css.index(selector)
            block = self.css[start:self.css.index("}", start)]
            self.assertIn("container-type: inline-size", block, selector)

    def test_split_uses_three_container_bands(self):
        self.assertIn("@container (max-width: 860px)", self.css)
        self.assertIn("@container (min-width: 1400px)", self.css)
        self.assertNotIn("@media (max-width: 1020px)", self.css)

    def test_settings_forms_fill_the_pane_then_cap_on_very_wide_screens(self):
        # V3.0-P4：设置页不再有 1200px 刚性上限，改为「全宽铺展 + 超宽屏舒适上限」。
        start = self.css.index(".settings-content > .page {")
        block = self.css[start:self.css.index("}", start)]
        self.assertIn("width: 100%", block)
        self.assertNotIn("max-width", block)
        self.assertNotIn("max-width: 1200px", self.css)

        # 舒适上限只由 1900px 的容器查询给出，且仍然居中。
        wide = "@container (min-width: 1900px) {"
        self.assertIn(wide, self.css)
        wide_block = self.css[self.css.index(wide):]
        wide_block = wide_block[:wide_block.index("}")]
        self.assertIn("max-width: 1760px", wide_block)
        self.assertIn("margin-inline: auto", wide_block)

    def test_grow_cards_release_the_fixed_table_cap(self):
        self.assertIn(".card.grow", self.css)
        self.assertIn("max-height: none", self.css)

    def test_context_menu_and_clipboard_fallback_exist(self):
        self.assertIn('role="menu"', self.menu)
        self.assertIn("export async function copyText", self.menu)
        self.assertIn("execCommand(\"copy\")", self.menu)
        self.assertIn(".ctx-menu", self.css)

    def test_library_rows_share_one_menu(self):
        self.assertIn("useContextMenu()", self.library)
        self.assertIn("<ContextMenu menu={menu} onClose={closeMenu} />", self.library)
        self.assertIn("onContextMenu", self.library)
        self.assertIn("onDoubleClick", self.library)
        self.assertIn("createPortal", self.library)

    def test_discover_row_is_a_single_compact_strip(self):
        self.assertIn("ClipboardPaste", self.discover)
        # V3.5-W23/24：单文件 `file_path: path` 已被批量契约取代——一次任务只认
        # 一种输入，路径走 `file_paths: paths`（后端同一个 discover 入口）。
        self.assertIn("file_paths: paths", self.discover)
        self.assertIn("api.discoverStart", self.discover)
        self.assertIn("looksLikePath", self.discover)
        self.assertIn("onPaste", self.discover)
        self.assertNotIn("dropzone", self.discover)

    def test_terminal_uses_a_split_button_and_the_gate(self):
        self.assertIn("term-new-split", self.dock)
        self.assertIn("PRESET_KEY", self.dock)
        self.assertIn("wait_ready: !reused", self.dock)
        self.assertIn("submit: true", self.dock)
        self.assertIn("/api/terminal/sessions", self.dock)

    def test_one_click_stops_when_chrome_cannot_start(self):
        self.assertIn("if (!(await launchChrome())) return;", self.acquire)
        self.assertIn("等待终端就绪", self.acquire)


if __name__ == "__main__":
    unittest.main()
