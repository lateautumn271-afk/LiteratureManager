"""V3.1 Wave 7：ADR-0003 审批面板 + 可扩展多 Agent 引擎注册表。

守六件事：

1. **审批面板看得见全部动作**：``/plan`` 回传 ``library_root``，前端才能把绝对
   路径裁成相对路径；缺了它 900 行的表格只能显示一长串盘符；
2. **打开计划文件不能越权**：``/api/libraries/plans/open`` 只认 16–64 位十六进制
   摘要，解析后必须落在 ``temp/ui_plans`` 之内，越界一律 400，不存在 404；
3. **Agent 注册表是纯数据**：内置预设只含名称/期望二进制名/环境变量提示，源码里
   没有任何一台机器的路径；``effective_agents`` 把"用户显式命令"与"PATH 探测"
   分开表达，未安装 ≠ 不可配置；
4. **零密钥**：环境变量名里含 token / key / secret / password / credential 的
   条目在规范化层就被拒绝（``E_SECRET_FIELD``），HTTP 层与 ``validate()`` 各挡
   一次；
5. **终端接受任意引擎**：``_plan`` 为每个已注册引擎生成 PowerShell 引号安全的
   命令，缺命令时退回 shell 并留下提示行——不静默失败；
6. **提示词门认识新引擎**：Codex / Claude Code / OpenCode / CodeBuddy / ``PS>``
   都算就绪，普通输出不算。

全程离线：没有真实网络、没有启动任何进程、没有弹阅读器。
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from aiohttp import ClientSession  # noqa: E402

from litman.portable import (  # noqa: E402
    BUILTIN_AGENT_PRESETS,
    PortableConfig,
    PortableError,
    effective_agents,
    init_portable_root,
    load_config,
    normalize_agent_entry,
    normalize_agents,
    save_config,
)
from litman.server import stage3_bridge as sb  # noqa: E402
from litman.server.pty_manager import TerminalManager  # noqa: E402

BUILTIN_IDS = ("codebuddy", "codex", "claude", "opencode")


# --------------------------------------------------------------------------- #
# pure: 单条 agent 规范化
# --------------------------------------------------------------------------- #


class AgentEntryTests(unittest.TestCase):
    def test_builtin_presets_are_generic_metadata_only(self):
        """预设里不许出现任何绝对路径——源码是会被打包、被分享的。"""
        for preset in BUILTIN_AGENT_PRESETS:
            self.assertIn(preset["id"], BUILTIN_IDS)
            self.assertTrue(preset["name"])
            self.assertTrue(preset["binaries"])
            for binary in preset["binaries"]:
                self.assertNotIn("\\", binary)
                self.assertNotIn("/", binary)
                self.assertNotIn(":", binary)
            hint = preset["default_env_hint"]
            self.assertNotIn("\\", hint)
            self.assertNotIn("/", hint)

    def test_name_and_preset_default_from_the_registry(self):
        entry = normalize_agent_entry({"id": "codex"})
        self.assertEqual(entry["name"], "Codex CLI")
        self.assertEqual(entry["preset"], "codex")
        self.assertEqual(entry["args"], [])
        self.assertEqual(entry["env"], {})
        self.assertTrue(entry["enabled"])

    def test_id_shape_is_enforced(self):
        for bad in ("", "1 codex", "codex!", "x" * 41, "-codex", "codex/x",
                    "codex x"):
            with self.assertRaises(PortableError) as caught:
                normalize_agent_entry({"id": bad})
            self.assertEqual(caught.exception.code, "E_AGENT_ID", bad)

    def test_ids_are_casefolded_not_rejected(self):
        """``Codex`` is a typo of casing, not a different engine."""
        entry = normalize_agent_entry({"id": "Codex"})
        self.assertEqual(entry["id"], "codex")
        self.assertEqual(entry["preset"], "codex")

    def test_reserved_shell_ids_are_refused(self):
        for reserved in ("powershell", "pwsh", "cmd"):
            with self.assertRaises(PortableError) as caught:
                normalize_agent_entry({"id": reserved})
            self.assertEqual(caught.exception.code, "E_AGENT_ID")

    def test_zero_secret_env_is_a_hard_error(self):
        for key in ("OPENAI_API_KEY", "GITHUB_TOKEN", "db_password",
                    "AWS_SECRET_ACCESS_KEY", "GOOGLE_CREDENTIAL"):
            with self.assertRaises(PortableError) as caught:
                normalize_agent_entry({"id": "codex", "env": {key: "sentinel-value"}})
            self.assertEqual(caught.exception.code, "E_SECRET_FIELD", key)

    def test_non_secret_env_survives(self):
        entry = normalize_agent_entry(
            {"id": "codex", "env": {"CODEX_HOME": "D:/portable/codex"}})
        self.assertEqual(entry["env"], {"CODEX_HOME": "D:/portable/codex"})

    def test_args_must_be_a_list_of_strings(self):
        with self.assertRaises(PortableError) as caught:
            normalize_agent_entry({"id": "codex", "args": "--full-auto"})
        self.assertEqual(caught.exception.code, "E_AGENT_ARGS")
        with self.assertRaises(PortableError) as caught:
            normalize_agent_entry({"id": "codex", "args": ["--model", 3]})
        self.assertEqual(caught.exception.code, "E_AGENT_ARGS")

    def test_unknown_preset_is_refused(self):
        with self.assertRaises(PortableError) as caught:
            normalize_agent_entry({"id": "mine", "preset": "nope"})
        self.assertEqual(caught.exception.code, "E_AGENT_PRESET")

    def test_duplicate_ids_keep_first_position_last_value(self):
        merged = normalize_agents([
            {"id": "codex", "command": "first"},
            {"id": "mine", "name": "Mine", "command": "m"},
            {"id": "codex", "command": "second"},
        ])
        self.assertEqual([item["id"] for item in merged], ["codex", "mine"])
        self.assertEqual(merged[0]["command"], "second")


# --------------------------------------------------------------------------- #
# pure: 生效列表（预设 + 覆盖 + 旧字段）
# --------------------------------------------------------------------------- #


class EffectiveAgentsTests(unittest.TestCase):
    def test_builtin_four_are_always_listed_without_config(self):
        out = effective_agents(PortableConfig(), which_fn=lambda name: None)
        self.assertEqual([item["id"] for item in out], list(BUILTIN_IDS))
        self.assertTrue(all(item["builtin"] for item in out))
        self.assertTrue(all(not item["installed"] for item in out))

    def test_detection_is_reported_but_does_not_fake_a_configured_command(self):
        found = {"codex": r"D:\tools\codex\codex.exe"}

        def which(name):
            return found.get(name.strip(".ps1").replace(".cmd", "").replace(".exe", ""))

        out = {item["id"]: item for item in effective_agents(PortableConfig(), which_fn=which)}
        self.assertTrue(out["codex"]["installed"])
        self.assertEqual(out["codex"]["detected_command"], r"D:\tools\codex\codex.exe")
        self.assertEqual(out["codex"]["command"], "", "detection is not a user setting")
        self.assertEqual(out["codex"]["effective_command"], r"D:\tools\codex\codex.exe")
        self.assertFalse(out["claude"]["installed"])

    def test_legacy_codebuddy_fields_are_folded_in(self):
        config = PortableConfig(codebuddy_cli_path=r"C:\portable\cb\codebuddy.ps1",
                                codebuddy_config_dir=r"C:\portable\cb\data")
        out = {item["id"]: item for item in effective_agents(config, which_fn=lambda n: None)}
        self.assertEqual(out["codebuddy"]["command"], r"C:\portable\cb\codebuddy.ps1")
        self.assertEqual(out["codebuddy"]["env"]["CODEBUDDY_CONFIG_DIR"],
                         r"C:\portable\cb\data")
        self.assertTrue(out["codebuddy"]["installed"])

    def test_explicit_override_wins_over_legacy_fields(self):
        config = PortableConfig(
            codebuddy_cli_path=r"C:\legacy\codebuddy.ps1",
            agents=[{"id": "codebuddy", "command": "codebuddy",
                     "env": {"CODEBUDDY_CONFIG_DIR": "D:/new"}}])
        out = {item["id"]: item for item in effective_agents(config, which_fn=lambda n: None)}
        self.assertEqual(out["codebuddy"]["command"], "codebuddy")
        self.assertEqual(out["codebuddy"]["env"]["CODEBUDDY_CONFIG_DIR"], "D:/new")

    def test_custom_agent_is_appended_and_flagged(self):
        config = PortableConfig(agents=[{"id": "mycli", "name": "My CLI",
                                         "command": "C:/tools/mycli.exe"}])
        out = effective_agents(config, which_fn=lambda n: None)
        self.assertEqual(out[-1]["id"], "mycli")
        self.assertFalse(out[-1]["builtin"])
        self.assertTrue(out[-1]["installed"])

    def test_exactly_one_default_flag(self):
        config = PortableConfig(agents=[{"id": "mycli", "name": "Mine"}])
        out = effective_agents(config, which_fn=lambda n: None)
        self.assertEqual(sum(1 for item in out if item["is_default"]), 1)
        self.assertEqual([item["id"] for item in out if item["is_default"]], ["codebuddy"])

        config.default_agent_id = "mycli"
        out = effective_agents(config, which_fn=lambda n: None)
        self.assertEqual([item["id"] for item in out if item["is_default"]], ["mycli"])


# --------------------------------------------------------------------------- #
# pure: 配置往返与默认项归一
# --------------------------------------------------------------------------- #


class AgentConfigTests(unittest.TestCase):
    def test_roundtrip_preserves_agents_and_default(self):
        config = PortableConfig(
            default_agent_id="codex",
            agents=[{"id": "codex", "command": "codex", "args": ["--full-auto"],
                     "env": {"CODEX_HOME": "D:/codex"}, "cwd": "D:/work"}])
        again = PortableConfig.from_dict(config.to_dict())
        self.assertEqual(again.default_agent_id, "codex")
        self.assertEqual(again.agents[0]["args"], ["--full-auto"])
        self.assertEqual(again.agents[0]["env"], {"CODEX_HOME": "D:/codex"})
        self.assertEqual(again.agents[0]["cwd"], "D:/work")

    def test_unknown_default_falls_back_to_codebuddy(self):
        self.assertEqual(PortableConfig(default_agent_id="nope").default_agent_id,
                         "codebuddy")
        self.assertEqual(PortableConfig(default_agent_id="").default_agent_id, "codebuddy")

    def test_disabled_default_falls_back(self):
        config = PortableConfig(default_agent_id="mine",
                                agents=[{"id": "mine", "name": "Mine", "enabled": False}])
        self.assertEqual(config.default_agent_id, "codebuddy")

    def test_validate_rechecks_agents_written_after_construction(self):
        config = PortableConfig()
        config.agents = [{"id": "codex", "env": {"MY_TOKEN": "x"}}]
        with self.assertRaises(PortableError) as caught:
            config.validate()
        self.assertEqual(caught.exception.code, "E_SECRET_FIELD")


# --------------------------------------------------------------------------- #
# terminal: 每个引擎都能被正确地"计划"出来
# --------------------------------------------------------------------------- #


class _FakeProc:
    """Just enough of a ConPTY child for the pump thread to give up immediately."""

    def __init__(self, argv, cwd, env, dimensions):
        self.argv = list(argv)
        self.cwd = str(cwd)
        self.env = dict(env)
        self.dimensions = dimensions
        self.written = []
        self.exitstatus = 0

    def read(self, length=4096):
        return ""

    def isalive(self):
        return False

    def write(self, data):
        self.written.append(data)

    def setwinsize(self, rows, cols):
        return None

    def terminate(self, force=False):
        return None


class TerminalPlanTests(unittest.IsolatedAsyncioTestCase):
    def make_manager(self, config):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name) / "portable"
        root.mkdir(parents=True, exist_ok=True)
        self.spawned = []

        def spawn(argv, cwd, env, cols, rows):
            proc = _FakeProc(argv, cwd, env, (rows, cols))
            self.spawned.append(proc)
            return proc

        return TerminalManager(root, config, spawn_factory=spawn)

    async def test_codex_args_are_powershell_quoted(self):
        manager = self.make_manager(PortableConfig(
            default_agent_id="codex",
            agents=[{"id": "codex", "command": "codex",
                     "args": ["--model", "o3", "it's here"]}]))
        await asyncio.sleep(0)
        session = manager.create_session("codex")
        self.assertEqual(session["preset"], "codex")
        self.assertEqual(session["title"], "Codex CLI")
        argv = self.spawned[0].argv
        self.assertEqual(argv[:4], ["powershell.exe", "-NoLogo", "-NoExit", "-Command"])
        self.assertEqual(argv[4], "& 'codex' '--model' 'o3' 'it''s here'")
        manager.close_all()

    async def test_agent_cwd_and_env_are_applied(self):
        work = Path(tempfile.mkdtemp(prefix="lm-cwd-"))
        self.addCleanup(shutil.rmtree, work, True)
        manager = self.make_manager(PortableConfig(
            agents=[{"id": "mycli", "name": "My CLI", "command": "mycli.exe",
                     "env": {"MY_HOME": "D:/myhome"}, "cwd": str(work)}]))
        manager.create_session("mycli")
        proc = self.spawned[0]
        self.assertEqual(Path(proc.cwd), work.resolve())
        self.assertEqual(proc.env.get("MY_HOME"), "D:/myhome")
        self.assertEqual(proc.env.get("LITMAN_GUI_MANAGED"), "1")
        self.assertTrue(proc.env.get("TERM"))
        manager.close_all()

    async def test_environment_precedence(self):
        """Agent vars beat the legacy default; a value already exported wins over both."""
        manager = self.make_manager(PortableConfig(
            codebuddy_config_dir="D:/legacy-data",
            agents=[{"id": "mycli", "name": "Mine", "command": "mycli.exe",
                     "env": {"MY_HOME": "D:/myhome",
                             "CODEBUDDY_CONFIG_DIR": "D:/agent-data"}}]))
        agent = manager.agent("mycli")

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TERM", None)
            os.environ.pop("MY_HOME", None)
            os.environ.pop("CODEBUDDY_CONFIG_DIR", None)
            env = manager._environment(agent)
        self.assertEqual(env["TERM"], "xterm-256color")
        self.assertEqual(env["MY_HOME"], "D:/myhome")
        self.assertEqual(env["CODEBUDDY_CONFIG_DIR"], "D:/agent-data",
                         "an explicit agent setting outranks the legacy field")

        with mock.patch.dict(os.environ, {"MY_HOME": "from-shell"}, clear=False):
            env = manager._environment(agent)
        self.assertEqual(env["MY_HOME"], "from-shell",
                         "the user's own shell export must win")
        manager.close_all()

    async def test_missing_command_falls_back_with_a_notice(self):
        manager = self.make_manager(PortableConfig())
        session = manager.create_session("claude")
        self.assertEqual(session["title"], "PowerShell")
        self.assertEqual(self.spawned[0].argv, ["powershell.exe", "-NoLogo"])
        snapshot = manager.snapshot(session["id"])
        self.assertIn("[litman]", snapshot)
        self.assertIn("Claude Code", snapshot)
        self.assertIn("已回退到 PowerShell", snapshot)
        manager.close_all()

    async def test_configured_but_absent_path_falls_back_and_names_the_path(self):
        """A stale absolute path is a configuration error, not a shell mystery."""
        ghost = str(Path(tempfile.gettempdir()) / "no-such-agent-7f3a.exe")
        manager = self.make_manager(PortableConfig(
            agents=[{"id": "codebuddy", "command": ghost}]))
        session = manager.create_session("codebuddy")
        self.assertEqual(session["title"], "PowerShell")
        self.assertEqual(self.spawned[0].argv, ["powershell.exe", "-NoLogo"])
        snapshot = manager.snapshot(session["id"])
        self.assertIn(ghost, snapshot, "the notice must show the path the user typed")
        manager.close_all()

    async def test_a_bare_name_is_left_to_the_shell(self):
        """``codex`` on PATH must not be pre-flighted here: the tab's PATH is the truth."""
        manager = self.make_manager(PortableConfig(
            agents=[{"id": "codex", "command": "codex", "args": ["--full-auto"]}]))
        session = manager.create_session("codex")
        self.assertEqual(session["title"], "Codex CLI")
        self.assertEqual(manager.snapshot(session["id"]), "")
        manager.close_all()

    async def test_unknown_agent_is_refused(self):
        manager = self.make_manager(PortableConfig())
        with self.assertRaises(Exception) as caught:
            manager.create_session("does-not-exist")
        self.assertEqual(getattr(caught.exception, "code", ""), "E_PTY_PRESET")
        manager.close_all()

    async def test_shell_preset_has_no_notice_and_no_agent_env(self):
        manager = self.make_manager(PortableConfig())
        session = manager.create_session("powershell")
        self.assertEqual(session["preset"], "powershell")
        self.assertEqual(self.spawned[0].argv, ["powershell.exe", "-NoLogo"])
        self.assertEqual(manager.snapshot(session["id"]), "")
        manager.close_all()


# --------------------------------------------------------------------------- #
# stage3: 提示词门认识每一种引擎
# --------------------------------------------------------------------------- #


class PromptPatternTests(unittest.TestCase):
    def test_codebuddy_banner(self):
        self.assertTrue(sb.prompt_ready("\x1b[32mCodeBuddy\x1b[0m v1.2\n> "))

    def test_codex_caret_glyphs(self):
        # The real TUI paints a box, then the ``›`` caret on its own line.
        self.assertTrue(sb.prompt_ready(
            "\u256d\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u256e\n"
            "\u2502 >_ OpenAI Codex (v0.9) \u2502\n"
            "\u2570\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u256f\n\u203a \n"))
        self.assertTrue(sb.prompt_ready("OpenAI Codex\n> "))
        self.assertTrue(sb.prompt_ready("\u276f   "))

    def test_claude_code_banner(self):
        self.assertTrue(sb.prompt_ready("Welcome to Claude Code!\n\n> "))

    def test_opencode_wordmark(self):
        self.assertTrue(sb.prompt_ready("opencode v0.4\n> "))

    def test_powershell_prompt(self):
        self.assertTrue(sb.prompt_ready("PS E:\\portable\\litman>"))

    def test_plain_output_is_not_ready(self):
        for text in ("", "Resolving packages...\n", "100%|####| 12/12\n",
                     "CodeBuddy"):  # a banner without a caret is not a prompt yet
            self.assertFalse(sb.prompt_ready(text), text)


# --------------------------------------------------------------------------- #
# HTTP: 注册表 CRUD + 计划文件打开
# --------------------------------------------------------------------------- #


class _Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.lib = base / "lib-a"
        self.lib.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.opened: list = []

        from litman.server.app import start_server

        self.handle = await start_server(self.root, self.web, opener=self.opened.append)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    def headers(self, **extra) -> dict:
        merged = {"X-Litman-Token": self.token}
        merged.update(extra)
        return merged

    async def call(self, method: str, path: str, *, json_body=None):
        async with self.session.request(method, self.base + path, json=json_body,
                                        headers=self.headers(),
                                        allow_redirects=False) as response:
            return response.status, await response.json()

    def stored(self) -> PortableConfig:
        return load_config(self.paths)


class AgentApiTests(_Case):
    async def test_list_returns_presets_and_four_builtins(self):
        status, body = await self.call("GET", "/api/agents")
        self.assertEqual(status, 200, body)
        self.assertEqual([item["id"] for item in body["agents"]], list(BUILTIN_IDS))
        self.assertEqual(body["default_agent_id"], "codebuddy")
        self.assertEqual([item["id"] for item in body["presets"]], list(BUILTIN_IDS))
        self.assertEqual(body["legacy"]["codebuddy_cli_path"], "")
        # 零密钥：响应里不许出现任何环境变量的值
        self.assertEqual(json.dumps(body).count("sk-"), 0)

    async def test_upsert_custom_agent_persists_and_is_listed(self):
        status, body = await self.call("POST", "/api/agents", json_body={
            "id": "mycli", "name": "My CLI", "command": "C:/tools/mycli.exe",
            "args": ["--fast"], "env": {"MY_HOME": "D:/myhome"}, "cwd": "D:/work"})
        self.assertEqual(status, 201, body)
        listed = {item["id"]: item for item in body["agents"]}
        self.assertIn("mycli", listed)
        self.assertEqual(listed["mycli"]["args"], ["--fast"])
        self.assertTrue(listed["mycli"]["installed"])

        saved = self.stored()
        self.assertEqual([item["id"] for item in saved.agents], ["mycli"])
        self.assertEqual(saved.agents[0]["env"], {"MY_HOME": "D:/myhome"})

    async def test_upsert_codebuddy_mirrors_the_legacy_fields(self):
        status, body = await self.call("POST", "/api/agents", json_body={
            "id": "codebuddy", "command": "C:/cb/codebuddy.ps1",
            "env": {"CODEBUDDY_CONFIG_DIR": "C:/cb/data"}})
        self.assertEqual(status, 201, body)
        saved = self.stored()
        self.assertEqual(saved.codebuddy_cli_path, "C:/cb/codebuddy.ps1")
        self.assertEqual(saved.codebuddy_config_dir, "C:/cb/data")
        self.assertEqual(body["legacy"]["codebuddy_cli_path"], "C:/cb/codebuddy.ps1")

    async def test_upsert_rejects_a_secret_env_with_400(self):
        status, body = await self.call("POST", "/api/agents", json_body={
            "id": "codex", "command": "codex",
            "env": {"OPENAI_API_KEY": "sk-live-must-not-be-stored"}})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_SECRET_FIELD")
        self.assertEqual(self.stored().agents, [], "nothing may be written on refusal")
        self.assertNotIn("sk-live-must-not-be-stored", json.dumps(body))

    async def test_upsert_rejects_a_bad_id_with_400(self):
        status, body = await self.call("POST", "/api/agents",
                                       json_body={"id": "Bad Id", "name": "x"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_AGENT_ID")

    async def test_make_default_then_delete_falls_back(self):
        await self.call("POST", "/api/agents", json_body={
            "id": "mycli", "name": "Mine", "command": "mycli.exe"})
        status, body = await self.call("POST", "/api/agents/default",
                                       json_body={"id": "mycli"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["default_agent_id"], "mycli")
        self.assertEqual(self.stored().default_agent_id, "mycli")

        status, body = await self.call("DELETE", "/api/agents/mycli")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["removed"])
        self.assertEqual(body["default_agent_id"], "codebuddy")
        self.assertEqual(self.stored().agents, [])

    async def test_delete_of_an_unoverridden_builtin_is_a_no_op(self):
        status, body = await self.call("DELETE", "/api/agents/codex")
        self.assertEqual(status, 200, body)
        self.assertFalse(body["removed"])

    async def test_default_cannot_point_at_an_unknown_agent(self):
        status, body = await self.call("POST", "/api/agents/default",
                                       json_body={"id": "ghost"})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_AGENT_UNKNOWN")

    async def test_terminal_presets_follow_the_registry(self):
        await self.call("POST", "/api/agents", json_body={
            "id": "mycli", "name": "Mine", "command": "mycli.exe"})
        status, body = await self.call("GET", "/api/terminal/sessions")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["presets"][0], "powershell")
        self.assertIn("mycli", body["presets"])
        self.assertEqual(body["default_agent_id"], "codebuddy")

    async def test_agents_route_requires_the_token(self):
        async with self.session.get(self.base + "/api/agents") as response:
            self.assertEqual(response.status, 401)
            self.assertEqual((await response.json())["error"], "E_ACCESS_DENIED")


class PlanInspectorApiTests(_Case):
    def register(self) -> None:
        from litman.db import Database

        database = Database(self.root)
        try:
            database.register_library("lib-a", "A", str(self.lib))
        finally:
            database.close()

    def add_work_with_file(self, *, doi: str, title: str, rel: str,
                           payload: bytes = b"%PDF-1.4 x", family: str = "Zhang",
                           year: int = 2021) -> None:
        import hashlib

        from litman.db import Database

        target = self.lib / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()

        database = Database(self.root)
        try:
            work_id = database.upsert_work(doi=doi, kind="ARTICLE", title=title,
                                           first_author_family=family, year=year,
                                           bib={"authors": [family], "year": year})
            file_id = database.upsert_file(library_id="lib-a", rel_path=rel,
                                           size_bytes=len(payload), sha256=digest,
                                           mtime_ns=target.stat().st_mtime_ns)
            database.link_work_file(work_id, file_id, "lib-a", is_primary=True)
        finally:
            database.close()

    async def test_plan_payload_carries_the_library_root(self):
        self.register()
        self.add_work_with_file(doi="10.1/root", title="A Study", rel="loose.pdf")
        status, plan = await self.call("POST", "/api/libraries/lib-a/plan",
                                       json_body={"kind": "organize"})
        self.assertEqual(status, 200, plan)
        self.assertEqual(Path(plan["library_root"]), self.lib.resolve())
        self.assertTrue(plan["actions"], "an organize plan over one loose PDF has an action")
        self.assertTrue(plan["actions"][0]["source_path"].startswith(str(self.lib.resolve())))

    async def test_open_returns_the_path_and_calls_the_opener(self):
        self.register()
        self.add_work_with_file(doi="10.1/open", title="Open Me", rel="loose.pdf")
        _, plan = await self.call("POST", "/api/libraries/lib-a/plan",
                                  json_body={"kind": "organize"})
        status, body = await self.call("POST", "/api/libraries/plans/open",
                                       json_body={"plan_sha256": plan["plan_sha256"]})
        self.assertEqual(status, 200, body)
        self.assertEqual(Path(body["path"]), Path(plan["plan_path"]))
        self.assertEqual(self.opened, [body["path"]])

    async def test_open_accepts_the_16_char_stem(self):
        plan_dir = self.paths.temp / "ui_plans"
        plan_dir.mkdir(parents=True, exist_ok=True)
        stem = "a1b2c3d4e5f60718"
        target = plan_dir / ("%s.json" % stem)
        target.write_text("{}", encoding="utf-8")
        status, body = await self.call("POST", "/api/libraries/plans/open",
                                       json_body={"plan_sha256": stem})
        self.assertEqual(status, 200, body)
        self.assertEqual(Path(body["path"]), target)
        self.assertEqual(self.opened, [str(target)])

    async def test_open_missing_plan_is_404(self):
        status, body = await self.call("POST", "/api/libraries/plans/open",
                                       json_body={"plan_sha256": "0" * 32})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_PLAN_MISSING")
        self.assertEqual(self.opened, [])

    async def test_open_refuses_traversal_and_short_digests(self):
        for bad in ("../../settings.json", "..%2f..%2fsettings", "zzzz", "",
                    "a" * 65, "0123456789abcdef/../x"):
            status, body = await self.call("POST", "/api/libraries/plans/open",
                                           json_body={"plan_sha256": bad})
            self.assertEqual(status, 400, (bad, body))
            self.assertEqual(body["error"], "E_PLAN_DIGEST", bad)
        self.assertEqual(self.opened, [])

    async def test_open_requires_the_token(self):
        async with self.session.post(self.base + "/api/libraries/plans/open",
                                     json={"plan_sha256": "0" * 32}) as response:
            self.assertEqual(response.status, 401)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
