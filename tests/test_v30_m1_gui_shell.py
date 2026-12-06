"""V3.0-M1：Win11 GUI 外壳 / 主题插件 SDK / 多标签 ConPTY 终端的离线验收。

守四件事：

1. **只有本机能连**：绑 ``127.0.0.1:0``，Host / Origin / token 三重校验，
   违规的 HTTP 与 WS 握手在升级前就被拒；
2. **空闲不占锁**：``/api/overview`` 读完即释放 ``.litman.lock``；
3. **主题是数据不是代码**：内置 3 套、外部 ``theme.json`` + ``theme.css`` 可加载，
   ``@import`` / ``url(https://…)`` 一律拒收；
4. **终端有始有终**：创建 / 写入 / 缩放 / 关闭后不留 ``powershell.exe``。

全部离线：没有真实外网请求，PTY 只跑本机 ``powershell.exe``。
"""

import asyncio
import ctypes
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from aiohttp import ClientSession, WSMsgType, WSServerHandshakeError  # noqa: E402

from litman.portable import (  # noqa: E402
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
    save_config,
)
from litman.server.app import start_server  # noqa: E402
from litman.server.auth import CSP_POLICY  # noqa: E402
from litman.server.themes import (  # noqa: E402
    BUILTIN_IDS,
    ThemeError,
    ThemeRegistry,
)

WINDOWS_ONLY = unittest.skipUnless(sys.platform == "win32", "ConPTY is Windows-only")


def _pid_alive(pid: int) -> bool:
    """True while the process exists (Windows: OpenProcess + exit code 259)."""
    if sys.platform != "win32":
        return False
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


class _ServerCase(unittest.IsolatedAsyncioTestCase):
    """Real loopback server on an ephemeral port + a throwaway portable root."""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        init_portable_root(self.root)
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text(
            "<!doctype html><html><head><title>t</title></head><body>x</body></html>",
            encoding="utf-8")
        self.handle = await start_server(self.root, self.web)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        # aiohttp finishes closing keep-alive transports on the next loop tick;
        # yield once so the sockets are gone before the loop is torn down.
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    def headers(self, **extra) -> dict:
        merged = {"X-Litman-Token": self.token}
        merged.update(extra)
        return merged


class LoopbackBindingTests(_ServerCase):
    async def test_binds_loopback_only_on_random_port(self):
        addresses = self.handle.runner.addresses
        self.assertTrue(addresses)
        self.assertEqual({address[0] for address in addresses}, {"127.0.0.1"})
        self.assertGreater(self.handle.port, 0)
        self.assertTrue(self.handle.url.startswith("http://127.0.0.1:"))
        self.assertTrue(self.handle.guard.origin.startswith("http://127.0.0.1:"))

    async def test_health_reports_shell_state(self):
        async with self.session.get(self.base + "/api/health",
                                    headers=self.headers()) as response:
            self.assertEqual(response.status, 200)
            payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["host"], "127.0.0.1:%d" % self.handle.port)
        self.assertFalse(payload["db_locked"])
        self.assertEqual(payload["active_theme"], "win11-system")
        self.assertEqual(payload["portable_root"], str(self.root))
        self.assertNotIn(self.token, json.dumps(payload))

    async def test_routes_are_local_api_only(self):
        """No proxy/forwarding route exists: only /api, /ws and the SPA fallback."""
        paths = [resource.canonical for resource in self.handle.app.router.resources()]
        for path in paths:
            self.assertTrue(
                path.startswith("/api/") or path.startswith("/ws/") or path == "/{tail}",
                path)
        for address in self.handle.runner.addresses:
            self.assertEqual(address[0], "127.0.0.1")


class AuthTests(_ServerCase):
    async def test_api_requires_token(self):
        async with self.session.get(self.base + "/api/health") as response:
            self.assertEqual(response.status, 401)
            payload = await response.json()
        self.assertEqual(payload["error"], "E_ACCESS_DENIED")

        async with self.session.get(self.base + "/api/health",
                                    headers={"X-Litman-Token": "wrong"}) as response:
            self.assertEqual(response.status, 401)

    async def test_cross_site_origin_is_rejected_for_http(self):
        async with self.session.get(self.base + "/api/health",
                                    headers=self.headers(Origin="http://evil.example")
                                    ) as response:
            self.assertEqual(response.status, 403)
        async with self.session.get(self.base + "/", headers={"Origin": "null"}) as response:
            self.assertEqual(response.status, 403)

    async def test_wrong_host_header_is_rejected(self):
        async with self.session.get(self.base + "/api/health",
                                    headers=self.headers(Host="evil.example")
                                    ) as response:
            self.assertEqual(response.status, 403)

    async def test_csp_and_index_token_injection(self):
        async with self.session.get(self.base + "/") as response:
            self.assertEqual(response.status, 200)
            html = await response.text()
            self.assertEqual(response.headers["Content-Security-Policy"], CSP_POLICY)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn('<meta name="litman-token" content="%s">' % self.token, html)
        self.assertNotIn("<script>", html, "token must not ride an inline script")

    async def test_ws_rejects_bad_token_and_bad_origin_before_upgrade(self):
        created = await self._create_powershell()
        sid = created["session"]["id"]
        url = self.base.replace("http://", "ws://") + "/ws/terminal/%s" % sid

        with self.assertRaises(WSServerHandshakeError) as caught:
            await self.session.ws_connect(url + "?token=wrong")
        self.assertEqual(caught.exception.status, 403)

        with self.assertRaises(WSServerHandshakeError) as caught:
            await self.session.ws_connect(url + "?token=" + self.token,
                                          headers={"Origin": "http://evil.example"})
        self.assertEqual(caught.exception.status, 403)

        with self.assertRaises(WSServerHandshakeError) as caught:
            await self.session.ws_connect(url + "?token=" + self.token,
                                          headers={"Origin": "http://127.0.0.1:1"})
        self.assertEqual(caught.exception.status, 403)

        self.handle.terminals.close_session(sid)

    async def _create_powershell(self) -> dict:
        async with self.session.post(self.base + "/api/terminal/sessions",
                                     json={"preset": "powershell", "cols": 100, "rows": 30},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 201)
            return await response.json()


class ShortLockTests(_ServerCase):
    async def test_overview_releases_lock_before_responding(self):
        lock = self.root / "data" / ".litman.lock"
        async with self.session.get(self.base + "/api/overview",
                                    headers=self.headers()) as response:
            self.assertEqual(response.status, 200)
            payload = await response.json()
            self.assertFalse(lock.exists(), "lock must be gone while the body is read")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["libraries"], 0)
        self.assertFalse(lock.exists())

    async def test_repeated_calls_do_not_leave_lock(self):
        for _ in range(5):
            async with self.session.get(self.base + "/api/overview",
                                        headers=self.headers()) as response:
                await response.json()
        self.assertFalse((self.root / "data" / ".litman.lock").exists())


class ThemeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "root"
        init_portable_root(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_pack(self, theme_id: str, payload: dict, css: str = "") -> Path:
        directory = self.root / "themes" / theme_id
        directory.mkdir(parents=True)
        (directory / "theme.json").write_text(json.dumps(payload), encoding="utf-8")
        if css:
            (directory / "theme.css").write_text(css, encoding="utf-8")
        return directory

    def _manifest(self, theme_id: str, tokens=None) -> dict:
        return {
            "schema": "lm.theme.v1",
            "id": theme_id,
            "name": "Test Pack",
            "version": "1.0.0",
            "author": "tester",
            "base": "dark",
            "backdrop": "acrylic",
            "tokens": tokens or {"--lm-bg": "#101010", "--lm-accent": "#ff8800"},
        }

    def test_three_builtin_themes(self):
        registry = ThemeRegistry(self.root)
        ids = [theme["id"] for theme in registry.summaries()]
        self.assertIn("win11-system", ids)
        self.assertIn("win11-light", ids)
        self.assertIn("win11-dark", ids)
        # Wave 10 added presets after the three core ids; the first three stay fixed.
        self.assertEqual(tuple(ids[:3]), BUILTIN_IDS[:3])
        system = registry.get("win11-system")
        self.assertTrue(system["system_auto"])
        self.assertIn("tokens_dark", system)
        self.assertEqual(registry.active()["id"], "win11-system")

    def test_external_pack_loads_with_css(self):
        self._write_pack("my-pack", self._manifest("my-pack"),
                         ".lm-card { border-radius: 3px; }")
        registry = ThemeRegistry(self.root)
        theme = registry.get("my-pack")
        self.assertIsNotNone(theme)
        self.assertFalse(theme["builtin"])
        self.assertEqual(theme["tokens"]["--lm-accent"], "#ff8800")
        self.assertIn("border-radius", theme["css"])
        # All built-ins plus the one external pack.
        self.assertEqual(len(registry.summaries()), len(BUILTIN_IDS) + 1)

    def test_malicious_css_is_rejected(self):
        self._write_pack("bad-import", self._manifest("bad-import"),
                         '@import url("https://evil.example/x.css");')
        registry = ThemeRegistry(self.root)
        theme = registry.get("bad-import")
        self.assertEqual(theme["error"]["code"], "E_THEME_CSS_INJECTION")
        with self.assertRaises(ThemeError):
            registry.select("bad-import")

    def test_malicious_token_value_is_rejected(self):
        self._write_pack("bad-token", self._manifest(
            "bad-token", {"--lm-bg": "url(https://evil.example/a.png)"}))
        registry = ThemeRegistry(self.root)
        self.assertEqual(registry.get("bad-token")["error"]["code"],
                         "E_THEME_TOKEN_INJECTION")

    def test_unknown_schema_and_bad_base_are_rejected(self):
        payload = self._manifest("bad-schema")
        payload["schema"] = "lm.theme.v2"
        self._write_pack("bad-schema", payload)
        payload = self._manifest("bad-base")
        payload["base"] = "sepia"
        self._write_pack("bad-base", payload)
        registry = ThemeRegistry(self.root)
        self.assertEqual(registry.get("bad-schema")["error"]["code"], "E_THEME_SCHEMA")
        self.assertEqual(registry.get("bad-base")["error"]["code"], "E_THEME_BASE")

    def test_template_export_is_commented_and_idempotent(self):
        registry = ThemeRegistry(self.root)
        directory = registry.export_template()
        manifest = json.loads((directory / "theme.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema"], "lm.theme.v1")
        self.assertEqual(manifest["id"], directory.name)
        self.assertTrue(manifest["_comment"])
        self.assertTrue((directory / "theme.css").is_file())
        with self.assertRaises(ThemeError) as caught:
            registry.export_template()
        self.assertEqual(caught.exception.code, "E_THEME_EXISTS")
        registry.reload()
        self.assertIn(directory.name, [theme["id"] for theme in registry.summaries()])

    def test_selection_persists_across_registry_instances(self):
        registry = ThemeRegistry(self.root)
        registry.select("win11-dark")
        settings = json.loads((self.root / "config" / "settings.json").read_text(
            encoding="utf-8"))
        self.assertEqual(settings["ui_theme"], "win11-dark")
        self.assertEqual(ThemeRegistry(self.root).active()["id"], "win11-dark")

    def test_reload_picks_up_new_pack(self):
        registry = ThemeRegistry(self.root)
        before = len(registry.summaries())
        self._write_pack("late-pack", self._manifest("late-pack"))
        self.assertEqual(len(registry.summaries()), before)
        registry.reload()
        self.assertEqual(len(registry.summaries()), before + 1)

    def test_missing_selected_theme_falls_back(self):
        directory = self._write_pack("temp-pack", self._manifest("temp-pack"))
        registry = ThemeRegistry(self.root)
        registry.select("temp-pack")
        self.assertEqual(registry.active()["id"], "temp-pack")
        directory.rename(directory.with_name("temp-pack.gone"))
        self.assertEqual(ThemeRegistry(self.root).active()["id"], "win11-system")


class PortableConfigCompatTests(unittest.TestCase):
    def test_old_settings_gain_ui_defaults(self):
        legacy = {
            "temp_max_bytes": 104857600,
            "temp_max_age_days": 7,
            "source_order": ["scihub", "openalex"],
            "workflow_mode": "two-stage",
            "proxy_url": None,
        }
        config = PortableConfig.from_dict(legacy)
        self.assertEqual(config.ui_theme, "win11-system")
        self.assertEqual(config.ui_terminal_dock, "bottom")
        self.assertEqual(config.campus_chrome_port, 9333)
        # V3.0 Wave 4：发布版不再内置任何开发机路径；缺省就是"未配置"。
        self.assertEqual(config.codebuddy_cli_path, "")
        self.assertEqual(config.codebuddy_config_dir, "")
        self.assertEqual(config.campus_lit_dir, "")

        payload = config.to_dict()
        for key in ("ui_theme", "ui_terminal_dock", "codebuddy_cli_path",
                    "codebuddy_config_dir", "campus_lit_dir", "campus_chrome_port",
                    "ui_language"):
            self.assertIn(key, payload)

    def test_round_trip_keeps_new_fields(self):
        config = PortableConfig(ui_theme="win11-dark", ui_terminal_dock="right",
                                campus_chrome_port=9444)
        again = PortableConfig.from_dict(config.to_dict())
        self.assertEqual((again.ui_theme, again.ui_terminal_dock, again.campus_chrome_port),
                         ("win11-dark", "right", 9444))

    def test_invalid_dock_and_port_are_rejected(self):
        with self.assertRaises(PortableError):
            PortableConfig(ui_terminal_dock="top")
        with self.assertRaises(PortableError):
            PortableConfig(campus_chrome_port=80)

    def test_legacy_settings_file_loads_and_saves(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            paths = init_portable_root(root)
            paths.settings.write_text(json.dumps({
                "temp_max_age_days": 3,
                "workflow_mode": "two-stage",
            }), encoding="utf-8")
            config = load_config(paths)
            self.assertEqual(config.temp_max_age_days, 3)
            self.assertEqual(config.ui_theme, "win11-system")
            config.ui_theme = "win11-light"
            save_config(paths, config)
            written = json.loads(paths.settings.read_text(encoding="utf-8"))
            self.assertEqual(written["ui_theme"], "win11-light")
            self.assertEqual(written["temp_max_age_days"], 3)


@WINDOWS_ONLY
class TerminalTests(_ServerCase):
    async def test_create_write_resize_close_leaves_no_process(self):
        async with self.session.post(self.base + "/api/terminal/sessions",
                                     json={"preset": "powershell", "cols": 100, "rows": 30},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 201)
            session = (await response.json())["session"]
        sid = session["id"]
        pid = session["pid"]
        self.assertTrue(_pid_alive(pid))

        await asyncio.sleep(1.2)
        manager = self.handle.terminals
        manager.write(sid, "echo LM_PTY_M1\r")
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if manager.snapshot(sid).count("LM_PTY_M1") >= 2:
                break
            await asyncio.sleep(0.2)
        self.assertGreaterEqual(manager.snapshot(sid).count("LM_PTY_M1"), 2)

        manager.resize(sid, 132, 44)
        self.assertEqual(manager.get(sid).process.getwinsize(), (44, 132))

        async with self.session.delete(
                self.base + "/api/terminal/sessions/%s" % sid,
                headers=self.headers()) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(manager.list_sessions(), [])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and _pid_alive(pid):
            await asyncio.sleep(0.2)
        self.assertFalse(_pid_alive(pid), "child process survived close_session")

    async def test_websocket_streams_and_accepts_commands(self):
        async with self.session.post(self.base + "/api/terminal/sessions",
                                     json={"preset": "powershell", "cols": 120, "rows": 30},
                                     headers=self.headers()) as response:
            session = (await response.json())["session"]
        sid = session["id"]
        url = self.base.replace("http://", "ws://") + "/ws/terminal/%s?token=%s" % (
            sid, self.token)
        websocket = await self.session.ws_connect(url, headers={"Origin": self.handle.guard.origin})
        try:
            ready = await asyncio.wait_for(websocket.receive(), timeout=10)
            self.assertEqual(ready.type, WSMsgType.TEXT)
            self.assertEqual(json.loads(ready.data)["type"], "ready")

            await websocket.send_json({"type": "resize", "cols": 100, "rows": 28})
            await websocket.send_json({"type": "input", "data": "echo LM_WS_M1\r"})

            seen = False
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and not seen:
                message = await asyncio.wait_for(websocket.receive(), timeout=10)
                if message.type == WSMsgType.TEXT and "LM_WS_M1" in message.data:
                    seen = True
                if message.type in (WSMsgType.CLOSE, WSMsgType.ERROR):
                    break
            self.assertTrue(seen, "terminal output did not reach the websocket")
        finally:
            await websocket.close()

        async with self.session.delete(
                self.base + "/api/terminal/sessions/%s" % sid,
                headers=self.headers()) as response:
            self.assertEqual(response.status, 200)

    async def test_codebuddy_preset_falls_back_when_cli_missing(self):
        config = self.handle.terminals.config
        config.codebuddy_cli_path = str(self.root / "does-not-exist.ps1")
        async with self.session.post(self.base + "/api/terminal/sessions",
                                     json={"preset": "codebuddy", "cols": 100, "rows": 30},
                                     headers=self.headers()) as response:
            self.assertEqual(response.status, 201)
            session = (await response.json())["session"]
        await asyncio.sleep(1.0)
        manager = self.handle.terminals
        self.assertIn("PowerShell", manager.snapshot(session["id"]))
        manager.close_session(session["id"])

    async def test_close_all_kills_every_tab(self):
        manager = self.handle.terminals
        pids = []
        for _ in range(2):
            session = manager.create_session("powershell", 90, 26)
            pids.append(session["pid"])
        manager.close_all()
        self.assertEqual(manager.list_sessions(), [])
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(_pid_alive(pid) for pid in pids):
            await asyncio.sleep(0.2)
        self.assertFalse(any(_pid_alive(pid) for pid in pids))


if __name__ == "__main__":
    unittest.main()
