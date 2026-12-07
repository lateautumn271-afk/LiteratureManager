"""V3.2 Wave 14 验收：可移植技能包 + 多 Agent 零配置发现。

守五件事：

1. **权威技能可移植**：``skills/campus-literature-download`` 的三份文档存在、
   frontmatter 合法、只通过 ``$env:LITMAN_CLI`` 驱动 CLI、中文平台强制 PDF-only，
   并且不含任何开发机个人路径，也不再调用 GUI 可执行文件；
2. **投影永不碰用户自定义技能**：``sync_agent_skills`` 只写"与随包技能同名"的目录，
   ``.codebuddy`` / ``.claude`` / ``.agents`` 里任何别的技能目录都必须原样保留；
3. **重复投影幂等**：第二遍逐字节相同就不写盘，内容一个字节都不变；
4. **终端环境可自证**：``TerminalManager`` 为每个引擎注入六件套环境变量并把技能投进
   ``cwd``，用户 shell 里已有的同名变量永远赢；
5. **自检与打包同源**：``/api/diagnostics`` 在"便携根自带 skills/"时报告就绪，
   裸临时根仍保持 Wave 4 的未配置语义；打包工具镜像 skills/，同步脚本保住 BOM 与运行态目录。

全部离线：没有任何网络请求，浏览器与 PATH 都是替身。
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.portable import (  # noqa: E402
    PortableConfig,
    init_portable_root,
    save_config,
)
from litman.server import skill_sync  # noqa: E402
from litman.server.auth import AccessGuard, TOKEN_HEADER  # noqa: E402
from litman.server.pty_manager import SHELL_PRESET, TerminalManager  # noqa: E402
from litman.server.skill_sync import (  # noqa: E402
    AGENT_SKILL_DIRS,
    bundled_skills_dir,
    list_bundled_skills,
    sync_agent_skills,
)

SKILLS = REPO / "skills"
SKILL_DIR = SKILLS / "campus-literature-download"
SKILL_MD = SKILL_DIR / "SKILL.md"
REF_EN = SKILL_DIR / "references" / "publisher-routes-en.md"
REF_CN = SKILL_DIR / "references" / "publisher-routes-cn.md"
SKILL_NAME = "campus-literature-download"

SYNC_SCRIPT = REPO / "tools" / "sync_portable_dist.ps1"
BUILD_TOOL = REPO / "tools" / "build_portable_exe.py"

#: 开发机个人路径一律由片段拼出来，仓库本身也就不含可被扫描到的完整个人路径。
LEAK_PATTERNS = (
    "E:" + "\\" + "Softwares",
    "E:/" + "Softwares",
    "F:" + "\\" + "PapersBack",
    "C:" + "\\" + "Users" + "\\" + "Meteor",
    "__" + "Matters" + "__",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RuntimeError("cannot load %s" % path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------------- #
# 1. 随包技能文档
# --------------------------------------------------------------------------- #


class BundledSkillDocs(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.need_md = SKILL_MD.is_file()
        cls.need_refs = REF_EN.is_file() and REF_CN.is_file()

    def test_the_three_files_exist(self):
        self.assertTrue(SKILL_MD.is_file(), "缺少权威技能 SKILL.md")
        self.assertTrue(REF_EN.is_file(), "缺少英文出版商路由表")
        self.assertTrue(REF_CN.is_file(), "缺少中文平台路由表")

    def test_frontmatter_is_valid(self):
        meta = skill_sync.parse_skill_frontmatter(_read(SKILL_MD))
        self.assertEqual(meta.get("name"), SKILL_NAME)
        self.assertGreater(len(meta.get("description", "")), 40,
                           "description 太短，Agent 无法据此判断何时使用该技能")
        for path in (REF_EN, REF_CN):
            with self.subTest(reference=path.name):
                text = _read(path)
                self.assertTrue(text.startswith("# "), "参考文档缺少一级标题")
                self.assertGreater(len(text), 2000, "参考文档过于单薄")

    def test_the_skill_drives_the_portable_cli_only(self):
        text = _read(SKILL_MD)
        self.assertIn("litman-cli.exe", text)
        for variable in ("LITMAN_PORTABLE_ROOT", "LITMAN_CLI", "LITMAN_STAGING_DIR",
                         "LITMAN_MANIFEST_PATH", "LITMAN_CHROME_PORT"):
            self.assertIn(variable, text, "技能没有声明 %s" % variable)
        self.assertIn("$env:LITMAN_CLI", text, "命令调用必须走 $env:LITMAN_CLI")
        self.assertIn("& $env:LITMAN_CLI export", text)
        self.assertIn("& $env:LITMAN_CLI manual-import", text)

    def test_legacy_gui_executable_is_never_invoked(self):
        for path in (SKILL_MD, REF_EN, REF_CN):
            with self.subTest(doc=path.name):
                self.assertNotIn("LiteratureManager.exe", _read(path),
                                 "技能文档不得引导 Agent 去调用 GUI 可执行文件")

    def test_workflow_keeps_the_two_pass_contract(self):
        text = _read(SKILL_MD)
        for token in ("low_friction", "human_likely", "Pass 1", "Pass 2",
                      "[LM_ATTENTION]", "6–15", "LITMAN_GUI_MANAGED"):
            self.assertIn(token, text, "SKILL.md 缺少工作流要素 %s" % token)
        self.assertIn("6", text)

    def test_no_bypass_language_is_promised(self):
        text = _read(SKILL_MD)
        self.assertIn("No bypass", text)
        for forbidden in ("solve the captcha", "拖动滑块完成验证", "绕过验证码"):
            self.assertNotIn(forbidden, text)

    def test_port_is_loopback_and_never_the_debug_port(self):
        text = _read(SKILL_MD)
        self.assertIn("9333", text)
        self.assertIn("127.0.0.1", text)
        self.assertNotIn("LITMAN_CHROME_PORT = '9222'", text)
        self.assertIn("9222", text, "必须点名禁止 9222")

    def test_english_routes_cover_both_tiers(self):
        text = _read(REF_EN)
        tier1 = ("springer", "nature", "cup", "rsc", "ieee", "aps", "acm", "oup",
                 "sage", "iop", "jstor")
        tier2 = ("wiley", "elsevier", "pnas", "taylor_francis", "acs", "science",
                 "aip", "aps_physiology", "annual_reviews", "nejm", "pqdt")
        for name in tier1 + tier2:
            with self.subTest(publisher=name):
                self.assertIn(name, text, "英文路由表缺少 %s" % name)
        self.assertIn("low_friction", text)
        self.assertIn("human_likely", text)

    def test_chinese_routes_enforce_pdf_only(self):
        text = _read(REF_CN)
        for platform in ("cnki", "kns.cnki.net", "chn.oversea.cnki.net", "wanfang",
                         "d.wanfangdata.com.cn", "vip", "qikan.cqvip.com",
                         "chinaxiv", "cstr"):
            with self.subTest(platform=platform):
                self.assertIn(platform, text, "中文路由表缺少 %s" % platform)
        # PDF-only 的四条硬规则
        self.assertIn("PDF下载", text)
        self.assertIn("CAJ_ONLY_MANUAL", text)
        self.assertIn("绝不强制下载 `.caj`", text)
        self.assertIn("10–15", text)
        self.assertIn("滑块", text)
        self.assertIn("CARSI", text)
        # 非 DOI 条目的两条兜底
        self.assertIn("landing_url", text)
        self.assertIn("标题 + 第一作者", text)

    def test_chinese_routes_defer_instead_of_waiting(self):
        text = _read(REF_CN)
        self.assertIn("不拖动、不点击、不刷新重试", text)
        self.assertIn("整组", text)

    def test_no_developer_path_leaks_into_the_skill(self):
        for path in (SKILL_MD, REF_EN, REF_CN):
            text = _read(path)
            for needle in LEAK_PATTERNS:
                with self.subTest(doc=path.name, needle=needle):
                    self.assertNotIn(needle, text, "技能文档泄漏了开发机路径")


# --------------------------------------------------------------------------- #
# 2. 发现与投影
# --------------------------------------------------------------------------- #


class _Sandbox:
    """Mixin: a private temp root plus a portable tree factory."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)

    def make_portable(self, *, with_skills: bool = True) -> Path:
        root = self.base / "portable"
        root.mkdir(parents=True, exist_ok=True)
        if with_skills:
            shutil.copytree(SKILLS, root / "skills")
        return root


class BundledSkillDiscovery(_Sandbox, unittest.TestCase):
    def test_a_portable_bundle_wins_over_the_repo(self):
        root = self.make_portable()
        self.assertEqual(bundled_skills_dir(root), root / "skills")
        self.assertEqual(bundled_skills_dir(root, include_repo_fallback=False),
                         root / "skills")

    def test_repo_fallback_is_opt_in(self):
        root = self.make_portable(with_skills=False)
        self.assertIsNone(bundled_skills_dir(root, include_repo_fallback=False),
                          "裸根不应因为仓库里有 skills/ 就被判为就绪")
        self.assertEqual(bundled_skills_dir(root), SKILLS.resolve())

    def test_a_skills_dir_without_any_skill_md_is_not_a_bundle(self):
        root = self.make_portable(with_skills=False)
        (root / "skills" / "empty-one").mkdir(parents=True)
        self.assertIsNone(bundled_skills_dir(root, include_repo_fallback=False))

    def test_list_returns_name_description_and_paths(self):
        root = self.make_portable()
        entries = list_bundled_skills(root)
        self.assertTrue(entries)
        names = [entry["name"] for entry in entries]
        self.assertIn(SKILL_NAME, names)
        self.assertEqual(names, sorted(names, key=str.casefold), "列表必须稳定排序")
        entry = next(item for item in entries if item["name"] == SKILL_NAME)
        self.assertTrue(entry["description"])
        self.assertTrue(Path(entry["skill_md"]).is_file())
        self.assertEqual(Path(entry["dir"]), root / "skills" / SKILL_NAME)

    def test_list_is_empty_when_nothing_is_bundled(self):
        root = self.make_portable(with_skills=False)
        self.assertEqual(list_bundled_skills(root, include_repo_fallback=False), [])


class SyncAgentSkills(_Sandbox, unittest.TestCase):
    def _custom(self, workspace: Path) -> dict:
        """在每个 Agent 目录里种一个用户自建技能, 返回 {相对路径: 内容}。"""
        written = {}
        for relative in AGENT_SKILL_DIRS:
            folder = workspace / Path(relative) / "my-hand-written-skill"
            folder.mkdir(parents=True, exist_ok=True)
            body = "# my own skill\n\nhand edited, do not touch\n"
            (folder / "SKILL.md").write_text(body, encoding="utf-8")
            (folder / "notes.md").write_text("my private notes\n", encoding="utf-8")
            written[relative] = body
        return written

    def test_projects_into_every_agent_dir(self):
        root = self.make_portable()
        result = sync_agent_skills(root, root)
        self.assertEqual(Path(result["source"]), root / "skills")
        self.assertEqual(Path(result["workspace"]), root.resolve())
        synced = {item["name"] for item in result["synced"]}
        self.assertIn(SKILL_NAME, synced)
        for relative in AGENT_SKILL_DIRS:
            with self.subTest(agent_dir=relative):
                target = root / Path(relative) / SKILL_NAME
                self.assertTrue((target / "SKILL.md").is_file())
                self.assertTrue((target / "references" / "publisher-routes-en.md").is_file())
                self.assertTrue((target / "references" / "publisher-routes-cn.md").is_file())

    def test_custom_skills_survive_every_sync(self):
        root = self.make_portable()
        seeded = self._custom(root)
        sync_agent_skills(root, root)
        sync_agent_skills(root, root)
        for relative, body in seeded.items():
            folder = root / Path(relative) / "my-hand-written-skill"
            with self.subTest(agent_dir=relative):
                self.assertTrue(folder.is_dir(), "用户自建技能目录被删除")
                self.assertEqual((folder / "SKILL.md").read_text(encoding="utf-8"), body)
                self.assertTrue((folder / "notes.md").is_file())

    def test_bundled_copies_are_refreshed_but_repeat_sync_is_idempotent(self):
        root = self.make_portable()
        first = sync_agent_skills(root, root)
        self.assertTrue(first["synced"])
        target = root / Path(AGENT_SKILL_DIRS[0]) / SKILL_NAME / "SKILL.md"
        before = target.read_bytes()

        second = sync_agent_skills(root, root)
        self.assertEqual(second["synced"], [], "重复投影不应产生任何写操作")
        self.assertTrue(second["skipped"])
        self.assertTrue(all(item["reason"] == "up-to-date" for item in second["skipped"]))
        self.assertEqual(target.read_bytes(), before)

        # 升级后的新内容必须真的落盘（便携工作区是我们自己的副本）
        (root / "skills" / SKILL_NAME / "SKILL.md").write_text(
            _read(root / "skills" / SKILL_NAME / "SKILL.md") + "\n<!-- wave14 -->\n",
            encoding="utf-8")
        third = sync_agent_skills(root, root)
        self.assertTrue(third["synced"], "技能有变化时没有覆盖旧副本")
        self.assertIn("wave14", target.read_text(encoding="utf-8"))

    def test_external_workspace_never_clobbers_user_edits(self):
        root = self.make_portable()
        external = self.base / "my-campus-lit"
        external.mkdir()
        edited = "# 我自己改过的技能\n\n别覆盖我。\n"
        hand_edited = (AGENT_SKILL_DIRS[0], AGENT_SKILL_DIRS[2])
        for relative in hand_edited:
            folder = external / Path(relative) / SKILL_NAME
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "SKILL.md").write_text(edited, encoding="utf-8")
        # 中间那个 Agent 目录故意不存在：它必须被补齐，已存在的两个必须被尊重
        missing_dir = Path(AGENT_SKILL_DIRS[1])

        result = sync_agent_skills(external, root)

        for relative in hand_edited:
            with self.subTest(agent_dir=relative):
                kept = external / Path(relative) / SKILL_NAME / "SKILL.md"
                self.assertEqual(kept.read_text(encoding="utf-8"), edited,
                                 "外部自定义目录里的用户修改被覆盖了")
        self.assertEqual({item["reason"] for item in result["skipped"]}, {"exists"})
        self.assertEqual({item["name"] for item in result["skipped"]}, {SKILL_NAME})
        filled = external / missing_dir / SKILL_NAME / "SKILL.md"
        self.assertTrue(filled.is_file(), "缺失的 Agent 目录没有被补齐")
        self.assertIn(SKILL_NAME, filled.read_text(encoding="utf-8"))
        # Wave 16 起随包技能不止一个：缺失目录里补齐的是**全部**随包技能，
        # 而用户改过的那个只被跳过、绝不覆盖。
        self.assertEqual({item["name"] for item in result["synced"]},
                         {entry["name"] for entry in list_bundled_skills(root)})

    def test_without_a_bundle_the_result_is_empty_and_harmless(self):
        root = self.make_portable(with_skills=False)
        with mock.patch.object(skill_sync, "bundled_skills_dir", return_value=None):
            result = sync_agent_skills(root, root)
        self.assertEqual(result["source"], "")
        self.assertEqual(result["synced"], [])
        self.assertEqual(result["skipped"], [])
        self.assertFalse((root / Path(AGENT_SKILL_DIRS[0])).exists(),
                         "没有技能包时不应创建空的 Agent 目录")


# --------------------------------------------------------------------------- #
# 3. 终端环境注入
# --------------------------------------------------------------------------- #


class _FakeProc:
    """ConPTY 子进程的最小替身：泵线程会立刻放弃，但 argv/cwd/env 都留得下来。"""

    def __init__(self, argv, cwd, env, dimensions):
        self.argv = list(argv)
        self.cwd = str(cwd)
        self.env = dict(env)
        self.dimensions = dimensions
        self.written: list[str] = []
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


class TerminalEnvironment(_Sandbox, unittest.IsolatedAsyncioTestCase):
    def make_manager(self, root: Path, config: PortableConfig | None = None):
        self.spawned: list[_FakeProc] = []

        def spawn(argv, cwd, env, cols, rows):
            proc = _FakeProc(argv, cwd, env, (rows, cols))
            self.spawned.append(proc)
            return proc

        self.addCleanup(lambda: manager.close_all())
        manager = TerminalManager(root, config or PortableConfig(), spawn_factory=spawn)
        return manager

    async def _open(self, manager, preset):
        await asyncio.sleep(0)
        return manager.create_session(preset, 100, 30)

    async def test_every_engine_gets_the_portable_contract(self):
        root = self.make_portable()
        manager = self.make_manager(root)
        await self._open(manager, "codex")
        env = self.spawned[0].env

        self.assertEqual(env["LITMAN_PORTABLE_ROOT"], str(root.resolve()))
        self.assertEqual(env["LITMAN_STAGING_DIR"],
                         str(root.resolve() / "staging_browser"))
        self.assertEqual(env["LITMAN_MANIFEST_PATH"],
                         str(root.resolve() / "unresolved.json"))
        self.assertEqual(env["LITMAN_CHROME_PORT"], "9333")
        self.assertEqual(Path(env["LITMAN_SKILLS_DIR"]), root / "skills")
        # 装好的 CLI 走绝对路径，缺的时候退化成 PATH 上的裸命令
        self.assertIn("LITMAN_CLI", env)
        self.assertEqual(env["LITMAN_GUI_MANAGED"], "1")

    async def test_cli_falls_back_to_the_bare_command(self):
        root = self.make_portable()
        manager = self.make_manager(root)
        await self._open(manager, "codex")
        self.assertEqual(self.spawned[0].env["LITMAN_CLI"], "litman-cli")

        (root / "litman-cli.exe").write_bytes(b"MZ")
        manager.close_all()
        manager2 = self.make_manager(root)
        await self._open(manager2, "codex")
        self.assertEqual(self.spawned[0].env["LITMAN_CLI"],
                         str(root.resolve() / "litman-cli.exe"))

    async def test_skills_are_projected_into_the_session_cwd(self):
        root = self.make_portable()
        manager = self.make_manager(root)
        await self._open(manager, "claude")
        self.assertEqual(Path(self.spawned[0].cwd), root.resolve())
        for relative in AGENT_SKILL_DIRS:
            with self.subTest(agent_dir=relative):
                self.assertTrue(
                    (root / Path(relative) / SKILL_NAME / "SKILL.md").is_file(),
                    "终端打开后 Agent 在 cwd 里找不到 %s" % SKILL_NAME)

    async def test_shell_preset_skips_the_projection(self):
        root = self.make_portable(with_skills=False)
        manager = self.make_manager(root)
        await self._open(manager, SHELL_PRESET)
        self.assertFalse((root / Path(AGENT_SKILL_DIRS[0])).exists(),
                         "纯 PowerShell 标签页不该做技能投影")

    async def test_user_shell_exports_win(self):
        root = self.make_portable()
        manager = self.make_manager(root)
        override = {
            "LITMAN_CHROME_PORT": "9444",
            "LITMAN_STAGING_DIR": str(self.base / "my-staging"),
        }
        with mock.patch.dict(os.environ, override, clear=False):
            await self._open(manager, "codex")
        env = self.spawned[0].env
        self.assertEqual(env["LITMAN_CHROME_PORT"], "9444")
        self.assertEqual(env["LITMAN_STAGING_DIR"], str(self.base / "my-staging"))

    async def test_environment_is_still_callable_without_cwd(self):
        """Wave 7 之前的调用方只有 ``_environment(agent)``：签名必须向后兼容。"""
        root = self.make_portable()
        manager = self.make_manager(root)
        env = manager._environment(None)
        self.assertEqual(env["LITMAN_PORTABLE_ROOT"], str(root.resolve()))
        self.assertEqual(env["LITMAN_STAGING_DIR"],
                         str(root.resolve() / "staging_browser"))


# --------------------------------------------------------------------------- #
# 4. 自检 API
# --------------------------------------------------------------------------- #


class DiagnosticsBundled(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.root.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.paths = init_portable_root(self.root)
        self.guard = AccessGuard()

    async def asyncTearDown(self) -> None:
        if getattr(self, "client", None) is not None:
            await self.client.close()
        self._tmp.cleanup()

    async def _start(self, *, config: PortableConfig | None = None) -> None:
        from litman.server.app import create_app

        save_config(self.paths, config or PortableConfig())
        app = create_app(
            self.root, self.web,
            guard=self.guard,
            grobid_probe=lambda: {"available": False, "base": "http://127.0.0.1:8070"},
            which_fn=lambda name: None,
        )
        self.server = TestServer(app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.guard.bind(self.server.port)

    async def _diag(self) -> dict:
        response = await self.client.get(
            "/api/diagnostics", headers={TOKEN_HEADER: self.guard.token})
        self.assertEqual(response.status, 200)
        return await response.json()

    def _install_bundle(self) -> None:
        shutil.copytree(SKILLS, self.root / "skills")

    async def test_a_portable_root_with_bundled_skills_is_ready(self):
        self._install_bundle()
        cli = self.root / "bin" / "codebuddy.ps1"
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.write_text("# fake\n", encoding="utf-8")
        await self._start(config=PortableConfig(codebuddy_cli_path=str(cli)))

        payload = await self._diag()
        # Wave 16 加了第二个随包技能，自检必须如实报告整份技能包。
        self.assertEqual(payload["bundled_skills"],
                         [entry["name"] for entry in list_bundled_skills(self.root)])
        self.assertIn(SKILL_NAME, payload["bundled_skills"])
        codebuddy = payload["codebuddy"]
        self.assertTrue(codebuddy["bundled_ready"])
        # 没有配置 campus_lit_dir，但随包技能让 Stage-3 依然可用
        self.assertFalse(codebuddy["campus_lit"]["configured"])
        self.assertFalse(codebuddy["campus_lit"]["ready"])
        self.assertTrue(codebuddy["ready"], "随包技能就绪时 codebuddy 应判为可用")

    async def test_bundled_skills_without_a_cli_are_not_ready(self):
        self._install_bundle()
        await self._start()
        payload = await self._diag()
        self.assertTrue(payload["codebuddy"]["bundled_ready"])
        self.assertFalse(payload["codebuddy"]["ready"])

    async def test_a_bare_root_keeps_the_wave4_semantics(self):
        await self._start()
        payload = await self._diag()
        self.assertEqual(payload["bundled_skills"], [],
                         "裸临时根不应借用仓库里的 skills/")
        self.assertFalse(payload["codebuddy"]["bundled_ready"])
        self.assertFalse(payload["codebuddy"]["ready"])
        self.assertFalse(payload["codebuddy"]["campus_lit"]["configured"])

    async def test_a_campus_dir_with_the_skill_stays_ready(self):
        campus = self.root.parent / "campus-lit"
        (campus / ".claude" / "skills" / SKILL_NAME).mkdir(parents=True)
        (campus / ".claude" / "skills" / SKILL_NAME / "SKILL.md").write_text(
            "---\nname: %s\n---\n" % SKILL_NAME, encoding="utf-8")
        cli = self.root.parent / "CodeBuddyCLI" / "bin" / "codebuddy.ps1"
        cli.parent.mkdir(parents=True, exist_ok=True)
        cli.write_text("# fake\n", encoding="utf-8")
        await self._start(config=PortableConfig(codebuddy_cli_path=str(cli),
                                                campus_lit_dir=str(campus)))
        payload = await self._diag()
        self.assertTrue(payload["codebuddy"]["campus_lit"]["ready"],
                        "投影到 .claude/skills 的技能也应算作 campus 目录就绪")
        self.assertTrue(payload["codebuddy"]["ready"])

    async def test_diagnostics_never_leak_developer_paths(self):
        self._install_bundle()
        await self._start()
        blob = json.dumps(await self._diag(), ensure_ascii=False)
        for needle in LEAK_PATTERNS:
            self.assertNotIn(needle, blob)


# --------------------------------------------------------------------------- #
# 5. 打包与同步脚本
# --------------------------------------------------------------------------- #


class PackagingIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tool = _load_module("lm_wave14_build_tool", BUILD_TOOL)

    def test_source_constant_and_frozen_fallback(self):
        self.assertEqual(Path(self.tool.SKILLS_SOURCE), REPO / "skills")
        destinations = {dest for _source, dest in self.tool.DATA}
        self.assertIn("litman/skills", destinations,
                      "缺失冻结兜底：_internal 里必须有一份技能副本")

    def test_sync_skills_mirrors_and_drops_stale_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "skills"
            (source / "demo" / "references").mkdir(parents=True)
            (source / "demo" / "SKILL.md").write_text("---\nname: demo\n---\n",
                                                      encoding="utf-8")
            (source / "demo" / "references" / "routes.md").write_text("routes\n",
                                                                     encoding="utf-8")
            dist = base / "dist" / "LiteratureManager"
            (dist / "skills" / "gone").mkdir(parents=True)
            (dist / "skills" / "gone" / "SKILL.md").write_text("stale\n", encoding="utf-8")

            with mock.patch.object(self.tool, "SKILLS_SOURCE", source):
                info = self.tool.sync_skills(dist)

            self.assertTrue((dist / "skills" / "demo" / "SKILL.md").is_file())
            self.assertTrue((dist / "skills" / "demo" / "references" / "routes.md").is_file())
            self.assertFalse((dist / "skills" / "gone").exists(), "旧技能必须被清掉")
            self.assertEqual(info["skills_files"], 2)
            self.assertGreater(info["skills_bytes"], 0)

    def test_sync_skills_refuses_to_ship_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(self.tool, "SKILLS_SOURCE", Path(tmp) / "missing"):
                with self.assertRaises(SystemExit):
                    self.tool.sync_skills(Path(tmp) / "dist")

    def test_dist_sync_script_keeps_bom_and_protects_runtime_state(self):
        raw = SYNC_SCRIPT.read_bytes()
        self.assertEqual(raw[:3], b"\xef\xbb\xbf", "同步脚本丢了 UTF-8 BOM")
        self.assertNotEqual(raw[:6], b"\xef\xbb\xbf\xef\xbb\xbf", "同步脚本出现重复 BOM")

        text = raw.decode("utf-8-sig")
        for name in ("config", "data", "cache", "logs", "reports", "backups", "temp",
                     "themes", "staging_browser", "staging_discovery", "chrome-profile",
                     ".codebuddy", ".claude", ".agents"):
            with self.subTest(protected=name):
                self.assertIn("'" + name + "'", text, "运行态目录未受保护：%s" % name)
        for name in (".litman.lock", "unresolved.json", "chrome-launch.log"):
            with self.subTest(protected_file=name):
                self.assertIn("'" + name + "'", text, "运行文件未受保护：%s" % name)
        self.assertNotIn("'skills'", text,
                         "skills/ 必须随打包产物被镜像，不能进保护清单")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
