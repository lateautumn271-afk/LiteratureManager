"""V3.0 Polish Pass 4：设置页全比例自适应 + 右下角提醒 + 出版商分组。

覆盖四块，全部离线、零真实弹窗、零真实窗口、零网络：

1. 配置：``ui_stage3_notifications`` 的默认值、旧配置兼容与写回；
2. 终端：``LITMAN_GUI_MANAGED``、``on_output`` 观察者隔离、attention 事件旁路；
3. 报告：出版商分层/执行顺序、稳定排序、``publisher_groups`` 与 schema 兼容；
4. 桥接：``[LM_ATTENTION]`` 解析/冷却/清除、置顶与通知的注入点、四个新路由；
5. 前端契约：设置页宽度、断点、双栏、帮助两列与提醒条所需的选择器都在。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.portable import (  # noqa: E402
    PortableConfig,
    init_portable_root,
    load_config,
    save_config,
)
from litman.reporting import exporter  # noqa: E402
from litman.server import app as server_app  # noqa: E402
from litman.server.pty_manager import TerminalManager, TerminalSession  # noqa: E402
from litman.server import stage3_bridge  # noqa: E402
from litman.server.stage3_bridge import (  # noqa: E402
    ATTENTION_COOLDOWN,
    BridgeInputError,
    Stage3Bridge,
    add_routes,
    parse_attention_line,
    stage3_prompt,
)

UI = REPO / "ui" / "src"


# --------------------------------------------------------------------------- #
# 1. 配置兼容
# --------------------------------------------------------------------------- #


class NotificationSetting(unittest.TestCase):
    def test_default_is_on(self):
        self.assertTrue(PortableConfig().ui_stage3_notifications)

    def test_old_settings_without_the_key_stay_on(self):
        config = PortableConfig.from_dict({"ui_theme": "win11-dark"})
        self.assertTrue(config.ui_stage3_notifications)

    def test_string_and_number_forms_are_understood(self):
        for raw, expected in (("false", False), ("off", False), (0, False),
                              ("true", True), ("on", True), (1, True), (None, True)):
            config = PortableConfig.from_dict({"ui_stage3_notifications": raw})
            self.assertEqual(config.ui_stage3_notifications, expected, raw)

    def test_a_typo_keeps_the_default_instead_of_muting_alerts(self):
        config = PortableConfig.from_dict({"ui_stage3_notifications": "maybe"})
        self.assertTrue(config.ui_stage3_notifications)

    def test_it_round_trips_through_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = init_portable_root(Path(tmp) / "portable")
            save_config(paths, PortableConfig(ui_stage3_notifications=False))
            self.assertFalse(load_config(paths).ui_stage3_notifications)
            self.assertFalse(json.loads(paths.settings.read_text("utf-8"))
                             ["ui_stage3_notifications"])

    def test_the_patch_api_accepts_it(self):
        self.assertIn("ui_stage3_notifications", server_app.UI_SETTING_KEYS)


# --------------------------------------------------------------------------- #
# 2. 终端：环境标识、输出观察者、旁路事件
# --------------------------------------------------------------------------- #


class _FakeProcess:
    """Blocks in ``read`` so the pump stays alive for the duration of the test."""

    exitstatus = 0

    def __init__(self) -> None:
        self.dead = threading.Event()

    def read(self, size=None):  # noqa: ARG002 - pywinpty signature
        self.dead.wait(5.0)
        raise EOFError

    def isalive(self):
        return not self.dead.is_set()


class TerminalObserver(unittest.IsolatedAsyncioTestCase):
    def test_gui_managed_flag_is_injected(self):
        manager = TerminalManager(Path("."))
        self.addCleanup(manager.close_all)
        env = manager._environment()
        self.assertEqual(env["LITMAN_GUI_MANAGED"], "1")

    async def test_output_reaches_the_observer(self):
        seen: list = []
        manager = TerminalManager(Path("."), output_observer=lambda sid, chunk: seen.append(
            (sid, chunk)))
        self.addCleanup(manager.close_all)
        session = TerminalSession("tab", "powershell", "T", _FakeProcess(),
                                  asyncio.get_running_loop(),
                                  on_output=manager._observe_output)
        session._broadcast("hello")
        self.assertEqual(seen, [("tab", "hello")])

    async def test_a_raising_observer_does_not_break_the_stream(self):
        def boom(_sid, _chunk):
            raise RuntimeError("watcher failed")

        queue_sink: list = []
        session = TerminalSession("tab", "powershell", "T", _FakeProcess(),
                                  asyncio.get_running_loop(), on_output=boom)
        queue = session.subscribe()
        session._broadcast("payload")
        queue_sink.append(queue.get_nowait())
        self.assertEqual(queue_sink, ["payload"], "观察者抛错不得影响订阅者")
        self.assertIn("payload", session.snapshot())

    async def test_attention_events_bypass_the_text_stream(self):
        session = TerminalSession("tab", "powershell", "T", _FakeProcess(),
                                  asyncio.get_running_loop())
        queue = session.subscribe()
        session.publish_event({"active": True, "publisher": "wiley"})
        await asyncio.sleep(0.05)
        payload = queue.get_nowait()
        self.assertEqual(payload["type"], "attention")
        self.assertEqual(payload["attention"]["publisher"], "wiley")
        self.assertEqual(session.snapshot(), "", "事件不得污染终端快照")


# --------------------------------------------------------------------------- #
# 3. 出版商分组与导出
# --------------------------------------------------------------------------- #


class PublisherOrdering(unittest.TestCase):
    def test_low_friction_publishers_come_first(self):
        order = exporter.PUBLISHER_EXECUTION_ORDER
        for name in ("springer", "nature", "cup", "rsc", "ieee", "aps", "acm",
                     "oup", "sage", "iop", "jstor"):
            self.assertEqual(exporter.publisher_tier(name), "low_friction", name)
            self.assertLess(order.index(name), order.index("wiley"), name)
        for name in ("wiley", "elsevier", "pnas", "taylor_francis", "acs",
                     "science", "unknown"):
            self.assertEqual(exporter.publisher_tier(name), "human_likely", name)

    def test_an_unknown_publisher_is_treated_as_human_likely(self):
        self.assertEqual(exporter.publisher_tier("some_new_press"), "human_likely")

    def test_the_prompt_is_one_line_and_mentions_grouping(self):
        text = stage3_prompt(manifest=Path("m.json"), staging=Path("s"), port=9333)
        self.assertNotIn("\n", text)
        self.assertIn("publisher_groups", text)
        self.assertIn("[LM_ATTENTION]", text)
        self.assertIn("跳过", text)
        self.assertIn("127.0.0.1:9333", text)


class GroupedManifest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.payload = {
            "job_id": 7,
            "library_id": "lib-a",
            "total_items": 5,
            "unresolved_count": 4,
            "success_rows": 1,
            "items": [
                {"job_item_id": 4, "doi": "10.1016/j.elsevier", "publisher_hint": "elsevier"},
                {"job_item_id": 3, "doi": "10.1038/nature", "publisher_hint": "nature"},
                {"job_item_id": 2, "doi": "10.1002/wiley", "publisher_hint": "wiley"},
                {"job_item_id": 1, "doi": "10.1007/springer", "publisher_hint": "springer"},
            ],
        }
        self._original = exporter.collect_unresolved
        exporter.collect_unresolved = lambda db, job_id: json.loads(
            json.dumps(self.payload))

    def tearDown(self) -> None:
        exporter.collect_unresolved = self._original
        self._tmp.cleanup()

    def test_groups_follow_the_execution_order(self):
        items = exporter.sort_unresolved(self.payload["items"])
        groups = exporter.group_publishers(items)
        hints = [group["publisher_hint"] for group in groups]
        self.assertEqual(hints, ["springer", "nature", "wiley", "elsevier"])
        self.assertEqual([item["doi"] for item in items],
                         ["10.1007/springer", "10.1038/nature", "10.1002/wiley",
                          "10.1016/j.elsevier"])
        tiers = {group["publisher_hint"]: group["tier"] for group in groups}
        self.assertEqual(tiers["springer"], "low_friction")
        self.assertEqual(tiers["elsevier"], "human_likely")
        self.assertEqual(sum(group["count"] for group in groups), 4)

    def test_the_manifest_writes_whatever_groups_the_collector_produced(self):
        items = exporter.sort_unresolved(self.payload["items"])
        self.payload["items"] = items
        self.payload["publisher_groups"] = exporter.group_publishers(items)
        out = self.base / "manifest.json"
        exporter.export_unresolved_manifest(None, 7, out)
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual([group["publisher_hint"] for group in payload["publisher_groups"]],
                         ["springer", "nature", "wiley", "elsevier"])

    def test_the_schema_and_counts_are_unchanged(self):
        out = self.base / "manifest.json"
        summary = exporter.export_unresolved_manifest(None, 7, out)
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], exporter.MANIFEST_SCHEMA)
        self.assertEqual(payload["unresolved_count"], 4)
        self.assertEqual(payload["total_items"], 5)
        self.assertEqual(summary["success_rows"], 1)
        self.assertEqual(len(payload["items"]), 4)
        self.assertIn("publisher_groups", summary)


# --------------------------------------------------------------------------- #
# 4. 注意力解析 + 桥接
# --------------------------------------------------------------------------- #


class AttentionParsing(unittest.TestCase):
    def test_full_marker(self):
        parsed = parse_attention_line(
            "[LM_ATTENTION] publisher=wiley count=3 reason=captcha | 需要人工验证")
        self.assertEqual(parsed, {"publisher": "wiley", "count": 3,
                                  "reason": "captcha", "message": "需要人工验证"})

    def test_bare_marker_and_missing_keys(self):
        parsed = parse_attention_line("\x1b[33m[LM_ATTENTION]\x1b[0m")
        self.assertEqual(parsed["publisher"], "unknown")
        self.assertEqual(parsed["count"], 0)
        self.assertEqual(parsed["reason"], "unknown")

    def test_text_without_the_marker_is_ignored(self):
        self.assertIsNone(parse_attention_line("publisher=wiley count=3"))

    def test_control_characters_are_stripped(self):
        parsed = parse_attention_line("[LM_ATTENTION] publisher=wiley\x07 count=2 | a\x00b")
        self.assertEqual(parsed["publisher"], "wiley")
        self.assertNotIn("\x00", parsed["message"])

    def test_a_multi_publisher_list_is_not_chopped_at_forty(self):
        # 真实场景：一次提醒同时点名 5 家出版商，40 字符会切成半个名字。
        line = ("[LM_ATTENTION] publisher=elsevier,science,taylor_francis,wiley,acs "
                "count=5 reason=captcha | 5 篇卡在验证")
        parsed = parse_attention_line(line)
        self.assertEqual(parsed["publisher"],
                         "elsevier,science,taylor_francis,wiley,acs")
        self.assertEqual(parsed["count"], 5)

    def test_the_publisher_ceiling_is_now_eighty(self):
        parsed = parse_attention_line("[LM_ATTENTION] publisher=%s count=1" % ("p" * 200))
        self.assertEqual(len(parsed["publisher"]), 80)
        # reason 没动，仍然是 40。
        parsed = parse_attention_line("[LM_ATTENTION] reason=%s count=1" % ("r" * 200))
        self.assertEqual(len(parsed["reason"]), 40)


class TrayNotification(unittest.TestCase):
    """右下角提醒的三个桌面边界：空白文案、点击目标、脚本里的 P/Invoke。

    全程不创建进程、不显示托盘图标：``subprocess.Popen`` 与两个 Win32 查询
    都被替换掉，只检查真正会交给 PowerShell 的那份 env 与脚本正文。
    """

    PORT = 9333
    PID = 4242
    HWND = 0x1A2B

    def _spawn(self, *, port=None, focus_chrome=False, message="有 3 篇要处理",
               pid="default", window="default"):
        captured: dict = {}

        class _FakeProc:
            pid = 0

        def _fake_popen(args, **kwargs):
            captured["args"] = list(args)
            captured["env"] = dict(kwargs.get("env") or {})
            return _FakeProc()

        resolved_pid = self.PID if pid == "default" else pid
        resolved_window = (self.HWND, "Campus Chrome") if window == "default" else window
        with mock.patch.object(stage3_bridge.subprocess, "Popen", _fake_popen), \
                mock.patch.object(stage3_bridge, "_tcp_listener_pid",
                                  lambda p: resolved_pid), \
                mock.patch.object(stage3_bridge, "_main_window",
                                  lambda p: resolved_window):
            stage3_bridge._default_notify(
                "LanguageManager", message,
                port=self.PORT if port is None else port,
                focus_chrome=focus_chrome)
        return captured

    def test_an_empty_message_never_reaches_showballoontip(self):
        # BalloonTipText 为空字符串时 WinForms 直接抛异常，提醒会彻底消失。
        for blank in ("", "   ", "\x00\x07"):
            captured = self._spawn(focus_chrome=False, message=blank)
            self.assertEqual(captured["env"]["LM_NOTIFY_MESSAGE"],
                             "请查看 LiteratureManager", repr(blank))

    def test_a_long_message_is_still_clipped(self):
        captured = self._spawn(focus_chrome=False, message="问" * 900)
        self.assertEqual(len(captured["env"]["LM_NOTIFY_MESSAGE"]), 400)

    def test_clicking_the_toast_targets_the_window_handle(self):
        captured = self._spawn(focus_chrome=True)
        self.assertEqual(captured["env"]["LM_NOTIFY_PID"], str(self.PID))
        self.assertEqual(captured["env"]["LM_NOTIFY_HWND"], str(self.HWND))

    def test_a_plain_toast_has_no_window_target(self):
        captured = self._spawn(focus_chrome=False)
        self.assertEqual(captured["env"]["LM_NOTIFY_HWND"], "")

    def test_a_missing_window_still_shows_the_toast(self):
        captured = self._spawn(focus_chrome=True, window=None)
        self.assertEqual(captured["env"]["LM_NOTIFY_HWND"], "")
        self.assertTrue(captured["args"], "没有窗口也照样要弹提醒")
        self.assertEqual(captured["env"]["LM_NOTIFY_MESSAGE"], "有 3 篇要处理")

    def test_a_missing_port_never_crashes(self):
        captured = self._spawn(port=0, focus_chrome=True)
        self.assertEqual(captured["env"]["LM_NOTIFY_HWND"], "")

    def test_unresolvable_port_still_shows_the_toast(self):
        captured = self._spawn(focus_chrome=True, pid=None)
        self.assertEqual(captured["env"]["LM_NOTIFY_PID"], "")
        self.assertEqual(captured["env"]["LM_NOTIFY_HWND"], "")
        self.assertTrue(captured["args"])

    def test_the_script_restores_a_minimised_window_with_win32(self):
        script = stage3_bridge._NOTIFY_SCRIPT
        # 目标窗口经环境变量传入，绝不拼进脚本正文。
        self.assertIn("$env:LM_NOTIFY_HWND", script)
        self.assertIn("Add-Type -TypeDefinition", script)
        # 点击后先用 SW_RESTORE(9) 还原，再抬到最前。
        self.assertIn("ShowWindow($h, 9)", script)
        self.assertIn("AllowSetForegroundWindow(-1)", script)
        self.assertIn("BringWindowToTop($h)", script)
        self.assertIn("SetForegroundWindow($h)", script)
        # Microsoft.VisualBasic 的 AppActivate 需要额外程序集、也还原不了最小化窗口。
        self.assertNotIn("Interaction]::AppActivate", script)
        self.assertNotIn("Add-Type -AssemblyName Microsoft.VisualBasic", script)

    def test_the_script_still_disposes_the_tray_icon(self):
        script = stage3_bridge._NOTIFY_SCRIPT
        self.assertIn("$notify.Dispose()", script)
        self.assertIn("$notify.Visible = $false", script)

    def test_the_hwnd_is_passed_as_a_64_bit_handle(self):
        # 64 位 HWND 不保证落在 Int32 范围内，脚本侧必须按 int64 解析。
        self.assertIn("[IntPtr][int64]$env:LM_NOTIFY_HWND", stage3_bridge._NOTIFY_SCRIPT)


class _Recorder:
    def __init__(self) -> None:
        self.calls: list = []
        self.fired = threading.Event()

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        self.fired.set()
        return None


class BridgeAttention(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = init_portable_root(Path(self._tmp.name) / "portable").root
        self.notifier = _Recorder()
        self.bridge = Stage3Bridge(self.root, notifier=self.notifier,
                                   chrome_focuser=lambda port, profile: {
                                       "focused": True, "pid": 42, "hwnd": 7,
                                       "title": "Campus", "port": port})
        self.app = web.Application()
        add_routes(self.app, self.bridge)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmp.cleanup()

    async def test_inactive_by_default(self):
        attention = (await (await self.client.get("/api/stage3/attention")).json())["attention"]
        self.assertFalse(attention["active"])
        self.assertEqual(attention["publisher"], "")

    async def test_output_marks_attention_and_notifies_once(self):
        self.bridge.observe_terminal_output("tab", "noise\r\n[LM_ATTENTION] publisher=wiley "
                                                   "count=2 reason=captcha | 验证\r\n")
        self.assertTrue(self.notifier.fired.wait(2.0))
        attention = (await (await self.client.get("/api/stage3/attention")).json())["attention"]
        self.assertTrue(attention["active"])
        self.assertEqual((attention["publisher"], attention["count"]), ("wiley", 2))
        args, kwargs = self.notifier.calls[0]
        self.assertIn("wiley", args[0])
        self.assertTrue(kwargs["focus_chrome"], "提醒必须可点击置顶")

    async def test_the_same_publisher_is_cooled_down(self):
        line = "[LM_ATTENTION] publisher=wiley count=1 reason=captcha | x"
        self.bridge.observe_terminal_output("tab", line)
        self.assertTrue(self.notifier.fired.wait(2.0))
        self.bridge.observe_terminal_output("tab", line)
        time.sleep(0.1)
        self.assertEqual(len(self.notifier.calls), 1, "冷却期内不得刷屏")
        self.assertLess(ATTENTION_COOLDOWN, 60)

    async def test_clear_resets_the_banner(self):
        self.bridge.observe_terminal_output(
            "tab", "[LM_ATTENTION] publisher=acs count=1 reason=login | x")
        cleared = (await (await self.client.post("/api/stage3/attention/clear")).json())
        self.assertFalse(cleared["attention"]["active"])
        self.assertFalse((await (await self.client.get(
            "/api/stage3/attention")).json())["attention"]["active"])

    async def test_notifications_off_still_raises_the_banner(self):
        paths = init_portable_root(self.root)
        save_config(paths, PortableConfig(ui_stage3_notifications=False))
        self.bridge.observe_terminal_output(
            "tab", "[LM_ATTENTION] publisher=acs count=4 reason=login | x")
        self.assertFalse(self.notifier.fired.wait(0.3), "关掉开关后不得弹系统通知")
        attention = (await (await self.client.get("/api/stage3/attention")).json())["attention"]
        self.assertTrue(attention["active"], "应用内提醒与系统通知是两回事")

    async def test_focus_chrome_reports_the_window(self):
        response = await self.client.post("/api/stage3/focus-chrome")
        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(payload["focused"])
        self.assertEqual(payload["pid"], 42)

    async def test_focus_chrome_maps_a_missing_window_to_404(self):
        def missing(port, profile):
            raise BridgeInputError("E_CHROME_WINDOW_NOT_FOUND", "没有进程")

        bridge = Stage3Bridge(self.root, chrome_focuser=missing)
        app = web.Application()
        add_routes(app, bridge)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.post("/api/stage3/focus-chrome")
            payload = await response.json()
            self.assertEqual(response.status, 404)
            self.assertEqual(payload["error"], "E_CHROME_WINDOW_NOT_FOUND")
        finally:
            await client.close()

    async def test_notify_clips_and_never_echoes_the_body(self):
        recorder = _Recorder()
        bridge = Stage3Bridge(self.root, notifier=recorder)
        app = web.Application()
        add_routes(app, bridge)
        client = TestClient(TestServer(app))
        await client.start_server()
        try:
            response = await client.post("/api/stage3/notify", json={
                "title": "T" * 400, "message": "M" * 900, "kind": "info"})
            payload = await response.json()
            self.assertEqual(response.status, 200)
            self.assertTrue(payload["sent"])
            self.assertNotIn("title", payload, "不要把正文回显给前端")
            title, message = recorder.calls[0][0][:2]
            self.assertLessEqual(len(title), 120)
            self.assertLessEqual(len(message), 400)
        finally:
            await client.close()

    async def test_unresolved_carries_attention(self):
        response = await self.client.get("/api/stage3/unresolved?job_id=latest")
        payload = await response.json()
        self.assertIn("attention", payload)
        self.assertFalse(payload["attention"]["active"])


# --------------------------------------------------------------------------- #
# 5. 前端契约
# --------------------------------------------------------------------------- #


class SettingsLayoutContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.css = (UI / "styles" / "app.css").read_text(encoding="utf-8")
        cls.shell = (UI / "pages" / "SettingsShell.tsx").read_text(encoding="utf-8")
        cls.sources = (UI / "pages" / "SettingsSources.tsx").read_text(encoding="utf-8")
        cls.acquire = (UI / "pages" / "AcquirePage.tsx").read_text(encoding="utf-8")
        cls.app = (REPO / "ui" / "src" / "App.tsx").read_text(encoding="utf-8")
        cls.types = (UI / "types.ts").read_text(encoding="utf-8")

    def test_the_rigid_settings_cap_is_gone(self):
        self.assertNotIn("max-width: 1200px", self.css)
        start = self.css.index(".settings-content > .page {")
        block = self.css[start:self.css.index("}", start)]
        self.assertNotIn("max-width", block)

    def test_the_reading_width_comes_from_a_container_query(self):
        self.assertIn("container-type: inline-size", self.css)
        start = self.css.index("@container (min-width: 1900px)")
        self.assertIn("max-width: 1760px", self.css[start:start + 200])

    def test_narrow_windows_collapse_the_settings_nav(self):
        start = self.css.index("@media (max-width: 760px) {")
        block = self.css[start:]
        self.assertIn("var(--lm-nav-collapsed)", block)
        self.assertIn(".settings-nav .nav-label", block)
        self.assertIn("14px 14px 22px", block)

    def test_theme_grid_and_palette_are_fluid(self):
        self.assertIn("repeat(auto-fill, minmax(220px, 1fr))", self.css)
        self.assertIn("repeat(auto-fit, minmax(136px, 1fr))", self.css)
        start = self.css.index(".card-head {")
        block = self.css[start:self.css.index("}", start)]
        self.assertIn("flex-wrap: wrap", block)

    def test_general_page_uses_a_responsive_grid(self):
        self.assertIn("repeat(auto-fit, minmax(340px, 1fr))", self.css)
        self.assertIn('className="settings-grid"', self.shell)
        self.assertIn("@container (max-width: 760px)", self.css)

    def test_terminal_card_has_the_toggle_and_a_test_button(self):
        self.assertIn("ui_stage3_notifications", self.shell)
        self.assertIn("/api/stage3/notify", self.shell)
        self.assertIn("测试提醒", self.shell)

    def test_sources_layout_is_two_column_only_above_1320(self):
        self.assertIn('className="settings-sources-layout"', self.sources)
        self.assertIn("settings-sources-aside", self.sources)
        start = self.css.index("@container (min-width: 1320px)")
        block = self.css[start:start + 420]
        self.assertIn("minmax(0, 1.6fr)", block)
        self.assertIn("minmax(320px, 0.85fr)", block)
        self.assertIn("position: sticky", block)

    def test_source_rows_wrap_instead_of_squeezing(self):
        start = self.css.index(".source-row {")
        block = self.css[start:self.css.index("}", start)]
        self.assertIn("flex-wrap: wrap", block)
        start = self.css.index("\n.source-name {")
        block = self.css[start:self.css.index("}", start)]
        self.assertIn("min-width: 0", block)

    def test_help_becomes_two_columns_on_wide_screens(self):
        start = self.css.index("@container (min-width: 1120px)")
        block = self.css[start:start + 500]
        self.assertIn("repeat(2, minmax(0, 1fr))", block)
        self.assertIn("gap: 10px", block)

    def test_help_copy_explains_the_new_flow(self):
        self.assertIn("出版商分组", self.shell)
        self.assertIn("自动跳过", self.shell)
        self.assertIn("置顶 Chrome", self.shell)

    def test_acquire_page_has_focus_button_groups_and_banner(self):
        self.assertIn("/api/stage3/focus-chrome", self.acquire)
        self.assertIn("置顶 Chrome", self.acquire)
        self.assertIn("publisherGroups", self.acquire)
        self.assertIn("attention-bar", self.acquire)
        self.assertIn("已处理", self.acquire)

    def test_the_shell_surfaces_attention_outside_the_download_page(self):
        self.assertIn("/api/stage3/attention", self.app)
        self.assertIn("attention-badge", self.app)
        self.assertIn("Stage3Attention", self.types)

    def test_built_assets_have_no_external_cdn(self):
        index = REPO / "ui" / "dist" / "index.html"
        if not index.is_file():  # pragma: no cover - build artefacts are optional
            self.skipTest("ui/dist 尚未构建")
        html = index.read_text(encoding="utf-8")
        self.assertNotIn("cdn.", html)
        self.assertNotIn("unpkg.com", html)
        self.assertNotIn("jsdelivr", html)


if __name__ == "__main__":
    unittest.main()
