"""V3.0 Polish Pass 4 + Pass 5：设置页自适应、右下角 Fluent 卡片、软换行提醒。

覆盖下列各块，全部离线、零真实弹窗、零真实窗口、零网络：

1. 配置：``ui_stage3_notifications`` 的默认值、旧配置兼容与写回；
2. 终端：``LITMAN_GUI_MANAGED``、``on_output`` 观察者隔离、attention 事件旁路；
3. 报告：出版商分层/执行顺序、稳定排序、``publisher_groups`` 与 schema 兼容；
4. 桥接：``[LM_ATTENTION]`` 解析/冷却/清除、置顶与通知的注入点、四个新路由；
5. 前端契约：设置页宽度、断点、双栏、帮助两列与提醒条所需的选择器都在。

Pass 5 追加：

6. 窄终端把 ``[LM_ATTENTION]`` 折成多行时仍能拼回一条完整逻辑行；
7. 右下角是滑入的 Win11 Fluent 卡片（不抢焦点、是/否两颗按钮、25 s 自动收）；
8. ``reason`` 翻译成一句自然中文问句；
9. Campus Chrome 档案保留会话 Cookie（``restore_on_startup``）；
10. 「下载与补齐」页直接展示待下载队列，可单条移除、可清空。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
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
from tests.ui_source import read_page_source  # noqa: E402

from tests.style_source import read_stylesheet  # noqa: E402
# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」，不是「types.ts 这一个文件」，
# 所以读取方式必须跟着编译器走（把 re-export 内联），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402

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
    """右下角提醒的桌面边界：空白文案、点击目标、脚本里的 P/Invoke。

    全程不创建进程、不显示卡片：``subprocess.Popen`` 与两个 Win32 查询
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

    def test_an_empty_message_still_produces_a_readable_card(self):
        # 空正文会让卡片只剩一条空白；兜底成一句人话，而不是让提醒消失。
        for blank in ("", "   ", "\x00\x07"):
            captured = self._spawn(focus_chrome=False, message=blank)
            self.assertEqual(captured["env"]["LM_NOTIFY_MESSAGE"],
                             "请查看 LiteratureManager", repr(blank))

    def test_a_long_message_is_still_clipped(self):
        captured = self._spawn(focus_chrome=False, message="问" * 900)
        self.assertEqual(len(captured["env"]["LM_NOTIFY_MESSAGE"]), 400)

    def test_both_buttons_get_their_labels_from_the_environment(self):
        captured = self._spawn(focus_chrome=False)
        self.assertEqual(captured["env"]["LM_NOTIFY_YES"], "是（回到页面）")
        self.assertEqual(captured["env"]["LM_NOTIFY_NO"], "否（稍后）")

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

    def test_the_hwnd_is_passed_as_a_64_bit_handle(self):
        # 64 位 HWND 不保证落在 Int32 范围内，脚本侧必须按 int64 解析。
        self.assertIn("[IntPtr][int64]$env:LM_NOTIFY_HWND", stage3_bridge._NOTIFY_SCRIPT)


class NotifyCardScript(unittest.TestCase):
    """托盘气泡换成了右下角滑入卡片：脚本正文必须满足 Fluent 卡片契约。"""

    def setUp(self) -> None:
        self.script = stage3_bridge._NOTIFY_SCRIPT

    def test_the_tray_balloon_is_gone_for_good(self):
        # Win11 专注助手会把气泡压成托盘里一个蓝色感叹号，等于没有提醒。
        self.assertNotIn("NotifyIcon", self.script)
        self.assertNotIn("ShowBalloonTip", self.script)
        self.assertNotIn("BalloonTip", self.script)

    def test_the_card_is_borderless_topmost_and_off_the_taskbar(self):
        self.assertIn("FormBorderStyle]::None", self.script)
        self.assertIn("TopMost = $true", self.script)
        self.assertIn("ShowInTaskbar = $false", self.script)
        self.assertIn("ClientSize = New-Object System.Drawing.Size(384, 158)", self.script)

    def test_it_never_steals_the_keyboard_focus(self):
        self.assertIn("ShowWithoutActivation", self.script)
        # WS_EX_NOACTIVATE / WS_EX_TOOLWINDOW / WS_EX_TOPMOST
        self.assertIn("0x08000000", self.script)
        self.assertIn("0x00000080", self.script)
        self.assertIn("0x00000008", self.script)
        self.assertIn("protected override CreateParams CreateParams", self.script)

    def test_the_fluent_palette_and_font_are_used(self):
        self.assertIn("#202020", self.script)
        self.assertIn("#4CC2FF", self.script)
        self.assertIn("#0078D4", self.script)
        self.assertIn("Microsoft YaHei UI", self.script)

    def test_every_piece_of_text_travels_via_the_environment(self):
        for name in ("LM_NOTIFY_TITLE", "LM_NOTIFY_MESSAGE", "LM_NOTIFY_YES",
                     "LM_NOTIFY_NO", "LM_NOTIFY_HWND"):
            self.assertIn("$env:%s" % name, self.script)

    def test_the_yes_button_restores_chrome_then_closes(self):
        # 点击「是」：先 SW_RESTORE(9) 还原最小化窗口，再抬到最前，再滑出。
        self.assertIn("[LmNotifyWin]::ShowWindow($h, 9)", self.script)
        self.assertIn("[LmNotifyWin]::AllowSetForegroundWindow(-1)", self.script)
        self.assertIn("[LmNotifyWin]::BringWindowToTop($h)", self.script)
        self.assertIn("[LmNotifyWin]::SetForegroundWindow($h)", self.script)
        self.assertIn("$script:yes.add_Click({ & $script:bringForward; & $script:dismiss })",
                      self.script)
        # Microsoft.VisualBasic 的 AppActivate 需要额外程序集、也还原不了最小化窗口。
        self.assertNotIn("Interaction]::AppActivate", self.script)
        self.assertNotIn("Add-Type -AssemblyName Microsoft.VisualBasic", self.script)

    def test_the_no_button_and_a_plain_click_just_dismiss(self):
        self.assertIn("$script:no.add_Click({ & $script:dismiss })", self.script)
        self.assertIn("$script:card.add_Click({ & $script:dismiss })", self.script)

    def test_it_slides_in_and_out_then_ends_the_process(self):
        self.assertIn("$script:slideIn", self.script)
        self.assertIn("$script:slideOut", self.script)
        self.assertIn("$script:remaining = 25", self.script)
        self.assertIn("$script:hover", self.script, "悬停时必须暂停倒计时")
        self.assertIn("[System.Windows.Forms.Application]::Exit()", self.script)
        self.assertIn("$script:form.Dispose()", self.script)

    def test_the_script_is_valid_powershell(self):
        exe = shutil.which("powershell.exe") or shutil.which("powershell")
        if os.name != "nt" or not exe:  # pragma: no cover - 仅在 Windows 校验
            self.skipTest("需要 Windows PowerShell 才能做 AST 校验")
        code = ("$e=$null;$t=$null;"
                "[void][System.Management.Automation.Language.Parser]::ParseFile("
                "$env:LM_AST_PATH,[ref]$t,[ref]$e);"
                "if ($e -and $e.Count -gt 0) {"
                "  $e | ForEach-Object { Write-Output $_.Message }; exit 1"
                "};"
                "Write-Output 'AST_OK'; exit 0")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "notify.ps1"
            # 带 BOM：PowerShell 5.1 的 ParseFile 才不会把中文注释当 ANSI 读。
            path.write_text(self.script, encoding="utf-8-sig")
            env = dict(os.environ)
            env["LM_AST_PATH"] = str(path)
            try:
                done = subprocess.run(
                    [exe, "-NoProfile", "-NonInteractive", "-Command", code],
                    env=env, capture_output=True, text=True, timeout=120)
            except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
                self.skipTest("PowerShell 不可用：%s" % exc)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("AST_OK", done.stdout)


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
        self.assertIn("Wiley", args[0], "标题用人看得懂的出版商名，不是小写机器名")
        self.assertIn("人机验证", args[1])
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
# 6. 窄终端软换行：[LM_ATTENTION] 折成多行仍要能解析
# --------------------------------------------------------------------------- #


class WrappedAttention(unittest.IsolatedAsyncioTestCase):
    """真实设备截图：60 列宽的右侧终端把一行标记折成了 2–4 行。

    单行匹配会丢掉 ``count`` / ``reason`` / ``message``，只剩一个 publisher。
    桥接必须把续行拼回一条逻辑行再解析。
    """

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = init_portable_root(Path(self._tmp.name) / "portable").root
        self.notifier = _Recorder()
        self.bridge = Stage3Bridge(self.root, notifier=self.notifier)

    async def asyncTearDown(self) -> None:
        self.notifier.fired.clear()
        self._tmp.cleanup()

    def _attention(self) -> dict:
        return self.bridge.attention_snapshot()

    def test_a_line_split_across_two_chunks_is_stitched(self):
        self.bridge.observe_terminal_output(
            "tab", "[LM_ATTENTION] publisher=nature,science,unknown\r\n")
        self.assertFalse(self._attention()["active"], "半个句子不应该先弹一次")
        self.bridge.observe_terminal_output(
            "tab", "count=5 reason=login,captcha | nature/science 需要登录\r\n")
        state = self._attention()
        self.assertTrue(state["active"])
        self.assertEqual(state["publisher"], "nature,science,unknown")
        self.assertEqual(state["count"], 5)
        self.assertEqual(state["reason"], "login,captcha")
        self.assertEqual(state["message"], "nature/science 需要登录")

    def test_a_line_split_inside_one_chunk_is_stitched(self):
        self.bridge.observe_terminal_output(
            "tab",
            "[LM_ATTENTION] publisher=wiley\r\n"
            "count=3 reason=captcha\r\n"
            "| wiley 有 3 篇卡在验证\r\n")
        state = self._attention()
        self.assertEqual((state["count"], state["reason"]), (3, "captcha"))
        self.assertIn("卡在验证", state["message"])

    def test_a_complete_line_fires_without_a_trailing_newline(self):
        # 旧行为必须保留：一次输出就是一行完整句子时，不许多等一块。
        self.bridge.observe_terminal_output(
            "tab", "[LM_ATTENTION] publisher=acs count=2 reason=login | 需要登录")
        self.assertTrue(self._attention()["active"])
        self.assertEqual(self._attention()["count"], 2)

    def test_a_bare_marker_still_raises_the_banner(self):
        self.bridge.observe_terminal_output("tab", "[LM_ATTENTION]")
        state = self._attention()
        self.assertTrue(state["active"])
        self.assertEqual(state["publisher"], "unknown")

    def test_the_four_line_ceiling_never_swallows_the_alert(self):
        chunk = (
            "[LM_ATTENTION] publisher=elsevier\r\n"
            "count=4\r\n"
            "reason=terms\r\n"
            "| 需要确认条款\r\n"
            "还有一句尾巴不该被吞掉\r\n"
        )
        self.bridge.observe_terminal_output("tab", chunk)
        state = self._attention()
        self.assertTrue(state["active"], "封顶后必须落地，不能一直等")
        self.assertEqual(state["count"], 4)
        self.assertEqual(state["reason"], "terms")

    def test_a_blank_line_closes_the_logical_line(self):
        self.bridge.observe_terminal_output(
            "tab", "[LM_ATTENTION] publisher=springer\r\n\ncount=1 reason=login\r\n")
        self.assertTrue(self._attention()["active"])
        self.assertEqual(self._attention()["publisher"], "springer")

    def test_a_new_paragraph_marker_stops_the_accumulation(self):
        self.bridge.observe_terminal_output(
            "tab",
            "[LM_ATTENTION] publisher=ieee\r\n"
            "✓ 已跳过 ieee\r\n"
            "count=9 reason=captcha\r\n")
        state = self._attention()
        self.assertTrue(state["active"])
        self.assertEqual(state["publisher"], "ieee")
        self.assertEqual(state["count"], 0, "✓ 之后的内容属于下一段，不能拼进来")

    def test_a_half_written_physical_line_waits_for_its_tail(self):
        self.bridge.observe_terminal_output(
            "tab", "[LM_ATTENTION] publisher=oup count=2 reason=lo")
        self.assertFalse(self._attention()["active"])
        self.bridge.observe_terminal_output("tab", "gin | 需要机构登录\r\n")
        state = self._attention()
        self.assertTrue(state["active"])
        self.assertEqual((state["count"], state["reason"]), (2, "login"))
        self.assertEqual(state["message"], "需要机构登录")

    def test_two_markers_in_one_chunk_are_both_parsed(self):
        self.bridge.observe_terminal_output(
            "tab",
            "[LM_ATTENTION] publisher=wiley count=1 reason=captcha | a\r\n"
            "[LM_ATTENTION] publisher=acs count=2 reason=login | b\r\n")
        deadline = time.monotonic() + 2.0
        while len(self.notifier.calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(len(self.notifier.calls), 2)


# --------------------------------------------------------------------------- #
# 7. reason -> 一句自然中文问句
# --------------------------------------------------------------------------- #


class AttentionQuestion(unittest.IsolatedAsyncioTestCase):
    def test_captcha_asks_about_the_human_check(self):
        self.assertEqual(stage3_bridge.attention_question("wiley", "captcha"),
                         "Wiley 弹出了人机验证，是否回到页面完成验证？")

    def test_login_asks_about_the_institution_login(self):
        for reason in ("login", "sso", "login,sso"):
            self.assertEqual(stage3_bridge.attention_question("wiley", reason),
                             "Wiley 需要机构登录，是否回到页面完成登录？", reason)

    def test_terms_asks_about_the_terms(self):
        self.assertEqual(stage3_bridge.attention_question("wiley", "terms"),
                         "Wiley 需要确认使用条款，是否回到页面确认？")

    def test_a_combination_falls_back_to_the_generic_question(self):
        for reason in ("login,captcha", "captcha,terms", "blocked", "", "unknown"):
            self.assertEqual(
                stage3_bridge.attention_question("wiley", reason),
                "Wiley 需要人工完成登录或人机验证，是否回到页面处理？", reason)

    def test_publisher_tokens_become_human_names(self):
        self.assertEqual(stage3_bridge.display_publisher("nature,science,unknown"),
                         "Nature、Science、未知出版商")
        self.assertEqual(stage3_bridge.display_publisher("taylor_francis"),
                         "Taylor & Francis")
        self.assertEqual(stage3_bridge.display_publisher("some_new_press"),
                         "some_new_press", "不认识的出版商原样显示，不猜")
        self.assertEqual(stage3_bridge.display_publisher(""), "未知出版商")

    async def test_the_toast_carries_the_question_and_the_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = init_portable_root(Path(tmp) / "portable").root
            recorder = _Recorder()
            bridge = Stage3Bridge(root, notifier=recorder)
            bridge.observe_terminal_output(
                "tab", "[LM_ATTENTION] publisher=wiley count=3 reason=captcha | 卡住")
            self.assertTrue(recorder.fired.wait(2.0))
            title, message = recorder.calls[0][0][:2]
            self.assertEqual(title, "需要人工处理 · Wiley（3 篇）")
            self.assertEqual(message, "Wiley 弹出了人机验证，是否回到页面完成验证？")
            self.assertTrue(recorder.calls[0][1]["focus_chrome"])


# --------------------------------------------------------------------------- #
# 8. Campus Chrome 档案：保留机构会话
# --------------------------------------------------------------------------- #


class ProfileSessionRestore(unittest.TestCase):
    def test_restore_on_startup_is_forced_on(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            (profile / "Default").mkdir(parents=True)
            prefs = profile / "Default" / "Preferences"
            prefs.write_text(json.dumps({
                "profile": {"exit_type": "Crashed"},
                "session": {"restore_on_startup": 0, "startup_urls": ["https://x"]},
                "download": {"default_directory": "D:/old"},
            }), encoding="utf-8")
            written = stage3_bridge.prepare_profile(profile, Path(tmp) / "staging")
            payload = json.loads(written.read_text(encoding="utf-8"))
            self.assertEqual(payload["session"]["restore_on_startup"], 1)
            self.assertEqual(payload["session"]["startup_urls"], ["https://x"],
                             "会话设置里其它键不得被动")
            self.assertEqual(payload["profile"]["exit_type"], "Normal")
            self.assertEqual(Path(payload["download"]["default_directory"]),
                             Path(tmp) / "staging")

    def test_the_login_credentials_files_are_left_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "profile"
            default = profile / "Default"
            default.mkdir(parents=True)
            cookies = default / "Cookies"
            login = default / "Login Data"
            cookies.write_bytes(b"SQLite format 3\x00cookies")
            login.write_bytes(b"SQLite format 3\x00login")
            stage3_bridge.prepare_profile(profile, Path(tmp) / "staging")
            self.assertEqual(cookies.read_bytes(), b"SQLite format 3\x00cookies")
            self.assertEqual(login.read_bytes(), b"SQLite format 3\x00login")

    def test_the_launch_flags_ask_chrome_to_restore_the_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = stage3_bridge.ChromeLaunchPlan(
                mode="builtin", port=9333, profile_dir=root / "profile",
                download_dir=root / "staging", browser=Path("chrome.exe"),
                family="chrome")
            captured: dict = {}

            class _FakeProc:
                pid = 1

            def _fake_popen(args, **kwargs):
                captured["argv"] = list(args)
                return _FakeProc()

            with mock.patch.object(stage3_bridge.subprocess, "Popen", _fake_popen):
                stage3_bridge._default_launch(plan)
            argv = captured["argv"]
            self.assertIn("--restore-last-session", argv)
            self.assertIn("--user-data-dir=%s" % (root / "profile"), argv)
            # 端口仍是我们自己的调试端口，绝不动 9222。
            self.assertIn("--remote-debugging-port=9333", argv)


# --------------------------------------------------------------------------- #
# 9. 「下载与补齐」直接展示待下载队列
# --------------------------------------------------------------------------- #


class QueuePreviewContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.acquire = read_page_source(UI / "pages" / "AcquirePage.tsx")
        cls.app = (REPO / "ui" / "src" / "App.tsx").read_text(encoding="utf-8")
        cls.css = read_stylesheet(UI / "styles" / "app.css")

    def test_the_page_takes_the_two_queue_callbacks(self):
        self.assertIn("onRemoveQueued: (index: number) => void", self.acquire)
        self.assertIn("onClearQueue: () => void", self.acquire)
        self.assertIn("onRemoveQueued={", self.app)
        self.assertIn("onClearQueue={", self.app)

    def test_the_control_badge_shows_the_pending_count(self):
        self.assertIn("条待下载", self.acquire)
        self.assertIn('queue.length ? " accent" : ""', self.acquire)

    def test_the_stage2_card_renders_the_queue_table(self):
        self.assertIn("待下载队列（", self.acquire)
        self.assertIn("download-queue", self.acquire)
        self.assertIn("已就绪，点击上方「开始下载」启动 Stage-2 自动下载", self.acquire)
        self.assertIn("清空队列", self.acquire)
        self.assertIn("queue.map(", self.acquire)
        self.assertIn("record.year", self.acquire)

    def test_a_row_can_be_removed_on_its_own(self):
        self.assertIn("onClick={() => onRemoveQueued(index)}", self.acquire)
        self.assertIn("queue-remove", self.acquire)

    def test_the_preview_has_styles_and_scrolls(self):
        self.assertIn(".queue-preview {", self.css)
        self.assertIn(".queue-remove {", self.css)
        start = self.css.index(".queue-preview .table-wrap {")
        self.assertIn("overflow: auto", self.css[start:start + 160])


# --------------------------------------------------------------------------- #
# 10. 前端契约
# --------------------------------------------------------------------------- #


class SettingsLayoutContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.css = read_stylesheet(UI / "styles" / "app.css")
        cls.shell = (UI / "pages" / "SettingsShell.tsx").read_text(encoding="utf-8")
        cls.help = (UI / "pages" / "HelpPage.tsx").read_text(encoding="utf-8")
        cls.sources = (UI / "pages" / "SettingsSources.tsx").read_text(encoding="utf-8")
        cls.acquire = read_page_source(UI / "pages" / "AcquirePage.tsx")
        cls.app = (REPO / "ui" / "src" / "App.tsx").read_text(encoding="utf-8")
        cls.types = read_types(UI / "types.ts")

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
        # V3.1 Wave 8: `auto-fit + 340px` 在 1080p/2K/4K 全屏下会铺出 3–5 列，
        # 四张卡只占一半宽度、右边一大片空白。固定两列才永远是整齐的 2×2，
        # 窄容器仍回落单列。
        start = self.css.index(".settings-grid {")
        block = self.css[start:self.css.index("}", start)]
        self.assertIn("repeat(2, minmax(0, 1fr))", block)
        self.assertIn("align-items: stretch", block)
        self.assertIn('className="settings-grid"', self.shell)
        self.assertIn("@container (max-width: 860px)", self.css)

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
        # Wave 4：帮助文案搬进了独立的「帮助与关于」页，设置壳只负责挂载它；
        # 「置顶 Chrome」这类操作文案跟着按钮留在下载页。
        self.assertIn("出版商分组", self.help)
        self.assertIn("自动跳过", self.help)
        self.assertIn("HelpPage", self.shell)
        self.assertIn("置顶 Chrome", self.acquire)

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


# --------------------------------------------------------------------------- #
# 11. Wave 1：重绘去重、占位符守卫、单实例卡片
# --------------------------------------------------------------------------- #


class _FakeToastProc:
    """Minimal stand-in for ``subprocess.Popen``: only poll/terminate matter."""

    def __init__(self) -> None:
        self.terminated = False

    def poll(self):
        return 1 if self.terminated else None

    def terminate(self):
        self.terminated = True


class AttentionDedupe(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = init_portable_root(Path(self._tmp.name) / "portable").root
        self.notifier = _Recorder()
        self.bridge = Stage3Bridge(self.root, notifier=self.notifier)

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    def _wait_calls(self, expected: int, timeout: float = 2.0) -> int:
        deadline = time.monotonic() + timeout
        while len(self.notifier.calls) < expected and time.monotonic() < deadline:
            time.sleep(0.02)
        return len(self.notifier.calls)

    def test_the_prompt_template_is_not_a_runtime_alert(self):
        # 提示词回显：``publisher=<出版商> count=<篇数> reason=<login|captcha>``
        for line in (
            "[LM_ATTENTION] publisher=<出版商> count=<篇数> reason=<login|captcha> | <一句话说明>",
            "[LM_ATTENTION] publisher=<comma-separated-publishers> count=3",
            "[LM_ATTENTION] publisher=<publisher> count=3 reason=<login|terms|captcha|blocked> | x",
        ):
            self.assertIsNone(parse_attention_line(line), line)

    def test_a_real_line_that_merely_mentions_a_placeholder_still_parses(self):
        parsed = parse_attention_line(
            "[LM_ATTENTION] publisher=wiley count=1 reason=captcha | 说明里有 <尖括号> 也不算模板")
        self.assertIsNotNone(parsed)

    async def test_a_conpty_repaint_never_fires_twice_even_after_the_cooldown(self):
        line = "[LM_ATTENTION] publisher=nature count=5 reason=login,captcha | 需要登录"
        with mock.patch.object(stage3_bridge, "ATTENTION_COOLDOWN", 0.0):
            self.bridge.observe_terminal_output("tab", line)
            self.assertEqual(self._wait_calls(1), 1)
            time.sleep(0.05)
            # 屏幕重绘：同样的物理行再来两次。
            self.bridge.observe_terminal_output("tab", line)
            self.bridge.observe_terminal_output("tab", line)
            time.sleep(0.2)
        self.assertEqual(len(self.notifier.calls), 1, "重绘不得复活旧提醒")

    async def test_a_new_count_is_a_new_event(self):
        with mock.patch.object(stage3_bridge, "ATTENTION_COOLDOWN", 0.0):
            self.bridge.observe_terminal_output(
                "tab", "[LM_ATTENTION] publisher=wiley count=1 reason=captcha | a")
            self.bridge.observe_terminal_output(
                "tab", "[LM_ATTENTION] publisher=wiley count=6 reason=captcha | a")
            self.assertEqual(self._wait_calls(2), 2)

    async def test_fingerprints_are_isolated_per_terminal_session(self):
        line = "[LM_ATTENTION] publisher=wiley count=2 reason=captcha | 验证"
        with mock.patch.object(stage3_bridge, "ATTENTION_COOLDOWN", 0.0):
            self.bridge.observe_terminal_output("tab-a", line)
            self.bridge.observe_terminal_output("tab-b", line)
            self.assertEqual(self._wait_calls(2), 2, "换一个会话就是新情况")

    async def test_clearing_the_banner_allows_a_genuine_repeat(self):
        line = "[LM_ATTENTION] publisher=wiley count=2 reason=captcha | 验证"
        with mock.patch.object(stage3_bridge, "ATTENTION_COOLDOWN", 0.0):
            self.bridge.observe_terminal_output("tab", line)
            self.bridge.clear_attention()
            self.bridge.observe_terminal_output("tab", line)
            self.assertEqual(self._wait_calls(2), 2)

    def test_a_new_card_terminates_the_previous_one(self):
        first = _FakeToastProc()
        second = _FakeToastProc()
        procs = [second]

        def _notify(*_args, **_kwargs):
            return procs[0]

        bridge = Stage3Bridge(self.root, notifier=_notify)
        bridge._active_toast_proc = first
        with mock.patch.object(stage3_bridge, "_signal_toast_close",
                               lambda *a, **k: True):
            bridge._fire_toast("t", "m")
        self.assertTrue(first.terminated, "旧卡片必须先被请走")
        self.assertIs(bridge._active_toast_proc, second)

    def test_an_already_dead_card_is_not_terminated_twice(self):
        dead = _FakeToastProc()
        dead.terminated = True
        bridge = Stage3Bridge(self.root, notifier=lambda *a, **k: _FakeToastProc())
        bridge._active_toast_proc = dead
        with mock.patch.object(stage3_bridge, "_signal_toast_close",
                               lambda *a, **k: True):
            bridge._fire_toast("t", "m")
        self.assertTrue(dead.terminated)

    def test_the_script_consumes_the_named_event(self):
        script = stage3_bridge._NOTIFY_SCRIPT
        self.assertIn("$env:LM_NOTIFY_EVENT", script)
        self.assertIn("EventWaitHandle", script)
        self.assertIn("WaitOne(0)", script)
        self.assertIn("$script:watch.Stop()", script)


if __name__ == "__main__":
    unittest.main()
