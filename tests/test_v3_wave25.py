"""V3.6.0 Wave 25：MCP 工作目录同步、待补齐清单可收尾、文献库批量操作。

这一波修的都是"生产上真的坏过"的东西，所以测试也按故障写，而不是按函数写：

1. **侧栏 Agent 看不到 litman MCP。** 客户端只从**自己的工作目录**向上找
   `.mcp.json`；旧代码只写 ``portable_root``。于是提示词让 Agent 调 MCP 工具，而
   工具根本不存在。这里同时钉住三件事：条目仍指向 ``portable_root``、目标目录里的
   别人的 server 一个不丢、坏 JSON 原样不动。
2. **CLI 兜底跑到别的盘符去。** 提示词只写 ``litman-cli``，Agent 搜到一个旧副本，
   那个副本连着另一个便携根，报"没有批次"。技能与提示词都必须显式给出
   ``$env:LITMAN_CLI`` / ``$env:LITMAN_PORTABLE_ROOT``，并禁止扫盘。
3. **待补齐清单永远收不了尾。** ``SKIPPED`` 本来就在 schema 的 CHECK 里，缺的只是
   "谁来写它"。这一条要守的底线是：放弃只写 ``job_items``，绝不动 ``works``、
   ``work_files`` 与硬盘。
4. **批量操作需要绝对路径。** 跨页选择如果再逐行去问"PDF 在哪"，就是 N+1。服务端
   在同一个 stat 循环里把 ``primary_abs_path`` 一起给出，前端只认它。

全程离线：没有任何真实网络、Zotero 用假服务、PTY 用假进程。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)
from tests.ui_source import read_page_source  # noqa: E402

import litman  # noqa: E402
# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402
from litman.db.database import Database  # noqa: E402
from litman.discovery import adjudication as adj  # noqa: E402
from litman.mcp import config_sync as cs  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.reporting import collect_unresolved  # noqa: E402
from litman.server import library_browse_api, stage3_bridge  # noqa: E402
from litman.server.pty_manager import TerminalManager  # noqa: E402

UI = REPO / "ui" / "src"
UI_APP = UI / "App.tsx"
UI_API = UI / "api.ts"
UI_TYPES = UI / "types.ts"
UI_EN = UI / "i18n" / "en.ts"
UI_ACQUIRE = UI / "pages" / "AcquirePage.tsx"
UI_LIBRARY = UI / "pages" / "LibraryPage.tsx"
UI_DISCOVER = UI / "pages" / "DiscoverPage.tsx"
UI_STYLES = UI / "styles"
UI_PKG = REPO / "ui" / "package.json"
SKILL = REPO / "skills" / "reference-adjudication" / "SKILL.md"
SYNC_PS1 = REPO / "tools" / "sync_portable_dist.ps1"
SYNC_WEB_PS1 = REPO / "tools" / "sync_portable_web.ps1"
ADJ_SRC = SRC / "litman" / "discovery" / "adjudication.py"

BROWSE_API = SRC / "litman" / "server" / "library_browse_api.py"
STAGE3 = SRC / "litman" / "server" / "stage3_bridge.py"
PTY = SRC / "litman" / "server" / "pty_manager.py"
DB_SRC = SRC / "litman" / "db" / "database.py"
EXPORTER = SRC / "litman" / "reporting" / "exporter.py"

#: 与 Wave 17~24 同一条规矩：个人路径一律片段拼接，仓库里拼不出完整路径。
LEAK_PATTERNS = (
    "C:" + "\\" + "Users" + "\\" + "Me" + "teor",
    "C:" + "/" + "Users" + "/" + "Me" + "teor",
    "E:" + "\\" + "Soft" + "wares",
    "F:" + "\\" + "Papers" + "Back",
    "__" + "Matters" + "__",
)

DOI_A = "10.1038/nature14539"
DOI_B = "10.1016/j.cell.2020.01.001"
KEY_FP = "fp:0123456789abcdef"


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


class _Box:
    """一个最小的便携根 + 一个库目录。

    ``init_portable_root`` 会建好 ``data/`` / ``config/`` 等目录，所以
    ``db_access.short_db`` 能直接开库；这也顺带证明生产路径本身就支持这种目录形状。
    """

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "portable"
        self.lib = self.tmp / "library"
        init_portable_root(self.root)
        self.lib.mkdir(parents=True, exist_ok=True)

    def cleanup(self) -> None:
        self._tmp.cleanup()


class _Fixtures(unittest.TestCase):
    """临时目录 + **唯一一个** 数据库连接。

    ``Database`` 拒绝同一把锁的第二个持有者（就算在同一个进程里），所以每个用例
    必须复用同一个实例；重复 ``Database(root)`` 会得到 E_DB_LOCKED，而不是一组
    独立的视图。
    """

    def setUp(self) -> None:
        self.box = _Box()
        self.root = self.box.root
        self.lib = self.box.lib
        self.addCleanup(self.box.cleanup)
        self._database: Database | None = None

    def db(self) -> Database:
        if self._database is None:
            self._database = Database(self.root)
            self.addCleanup(self._database.close)
        return self._database

    def release_db(self) -> None:
        """让出数据库锁，交给被测的 API 自己开连接。

        ``db_access.short_db`` / ``short_readonly_db`` 内部会新建一个
        ``Database``，而同一进程里的锁是**独占**的（见 ``_Fixtures`` 的说明）。
        所以"用夹具造数据 → 调 API"这种用例必须在中间显式让位；``close()``
        本身是幂等的，重复关闭不会报错。
        """
        database, self._database = self._database, None
        if database is not None:
            database.close()

    # -- helpers -----------------------------------------------------------

    def seed_library(self, library_id: str = "lib-a") -> None:
        database = self.db()
        database.register_library(library_id, "A", str(self.lib))
        self._seed_works(database, library_id)

    def _seed_works(self, database: Database, library_id: str) -> None:
        """三篇文献：英文有 DOI、中文只有命名空间键、第三篇用来验证不越界。"""
        pdf_a = self.lib / "Smith - 2020 - Crops.pdf"
        pdf_b = self.lib / "张三 - 2024 - 基因编辑.pdf"
        pdf_c = self.lib / "Lee - 2021 - Unseen.pdf"
        for path in (pdf_a, pdf_b, pdf_c):
            path.write_bytes(b"%PDF-1.4\n")
        self.work_a = database.upsert_work(doi=DOI_A, title="Crops and climate",
                                           first_author_family="Smith", year=2020,
                                           bib={"authors": ["Jane Smith"], "year": 2020})
        self.work_b = database.upsert_work(title="基因编辑综述", first_author_family="张三",
                                           year=2024, external_ids={"cnki_id": "CNKI20240301"},
                                           language="zh")
        self.work_c = database.upsert_work(doi=DOI_B, title="Unseen by Zotero",
                                           first_author_family="Lee", year=2021)
        for work_id, path, digest in ((self.work_a, pdf_a, "a"),
                                      (self.work_b, pdf_b, "b"),
                                      (self.work_c, pdf_c, "c")):
            file_id = database.upsert_file(library_id=library_id, rel_path=path.name,
                                           size_bytes=path.stat().st_size,
                                           sha256=digest * 64)
            database.link_work_file(work_id, file_id, library_id)


class _FakeProc:
    """PTY 假进程：只要 ``TerminalSession`` 用到的那几个方法存在即可。"""

    def __init__(self, argv, cwd, env, size) -> None:
        self.argv = list(argv)
        self.cwd = cwd
        self.env = dict(env)
        self.size = size
        self.written: list = []

    def isalive(self):
        return False

    def read(self):
        return ""

    def write(self, data):
        self.written.append(data)

    def setwinsize(self, rows, cols):
        return None

    def terminate(self, force=False):
        return None


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. MCP：写进「Agent 真正工作目录」的那一份
# --------------------------------------------------------------------------- #


class McpWorkspaceSync(_Fixtures):
    """``target_dir`` 只移动文件位置，绝不移动它所描述的服务。"""

    def setUp(self) -> None:
        super().setUp()
        self.campus = self.box.tmp / "campus_lit"
        self.campus.mkdir(parents=True, exist_ok=True)

    def test_target_dir_merges_without_losing_other_servers(self) -> None:
        existing = {
            "mcpServers": {
                "chrome-devtools": {"command": "npx", "args": ["chrome-devtools-mcp@latest"]},
            },
            "globalShortcut": "Ctrl+Shift+L",  # 未知顶层键：必须原样保留
        }
        (self.campus / ".mcp.json").write_text(json.dumps(existing), encoding="utf-8")

        report = cs.sync_mcp_config(self.root, target_dir=self.campus)
        self.assertTrue(report["ok"])
        self.assertTrue(report["written"])
        self.assertEqual(report["path"], str(self.campus / ".mcp.json"))

        payload = json.loads((self.campus / ".mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(payload["mcpServers"]), ["chrome-devtools", "litman"])
        self.assertEqual(payload["mcpServers"]["chrome-devtools"],
                         existing["mcpServers"]["chrome-devtools"])
        self.assertEqual(payload["globalShortcut"], "Ctrl+Shift+L")

        # 关键：条目的 command/args 仍然指向 portable_root，而不是 campus 目录。
        # ``json.dumps`` 会把反斜杠再转义一层，所以按转义后的形态比较。
        entry = payload["mcpServers"]["litman"]
        described = json.dumps(entry, ensure_ascii=False)
        self.assertIn(json.dumps(str(self.root))[1:-1], described)
        self.assertNotIn(json.dumps(str(self.campus))[1:-1], described)
        # 便携根自己没有被动过：每个目录一份，互不冒充。
        self.assertFalse((self.root / ".mcp.json").exists())

    def test_second_call_is_idempotent(self) -> None:
        first = cs.sync_mcp_config(self.root, target_dir=self.campus)
        self.assertTrue(first["written"])
        second = cs.sync_mcp_config(self.root, target_dir=self.campus)
        self.assertTrue(second["ok"])
        self.assertFalse(second["written"], "同一份配置不该被反复重写")

    def test_corrupt_workspace_config_is_left_byte_for_byte(self) -> None:
        path = self.campus / ".mcp.json"
        original = "{ this is not json"
        path.write_text(original, encoding="utf-8")

        report = cs.sync_mcp_config(self.root, target_dir=self.campus)
        self.assertFalse(report["ok"])
        self.assertFalse(report["written"])
        self.assertEqual(report["error"], "E_MCP_CONFIG_CORRUPT")
        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_mcp_servers_must_still_be_an_object(self) -> None:
        path = self.campus / ".mcp.json"
        path.write_text(json.dumps({"mcpServers": ["nope"]}), encoding="utf-8")
        report = cs.sync_mcp_config(self.root, target_dir=self.campus)
        self.assertFalse(report["ok"])
        self.assertEqual(report["error"], "E_MCP_CONFIG_SHAPE")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["mcpServers"], ["nope"])

    def test_merged_payload_reads_the_workspace_copy(self) -> None:
        (self.campus / ".mcp.json").write_text(json.dumps({
            "mcpServers": {"keep": {"command": "x"}},
        }), encoding="utf-8")
        payload = cs.merged_payload(self.root, target_dir=self.campus)
        self.assertEqual(sorted(payload["mcpServers"]), ["keep", "litman"])

    def test_read_report_points_at_the_workspace_copy(self) -> None:
        report = cs.read_mcp_config(self.root, target_dir=self.campus)
        self.assertFalse(report["exists"])
        self.assertEqual(report["path"], str(self.campus / ".mcp.json"))


class TerminalSessionSync(unittest.IsolatedAsyncioTestCase):
    """``create_session`` 必须同时照顾便携根与 Agent 的工作目录。

    必须是 ``IsolatedAsyncioTestCase``：``create_session`` 用
    ``asyncio.get_event_loop()`` 把进程接到会话上，纯同步用例在没有当前循环时
    会直接抛 RuntimeError——那是测试环境的问题，不是产品的问题。
    """

    def setUp(self) -> None:
        self.box = _Box()
        self.root = self.box.root
        self.addCleanup(self.box.cleanup)

    def _manager(self, agents: list, config: PortableConfig | None = None):
        spawned: list = []

        def spawn(argv, cwd, env, cols, rows):
            proc = _FakeProc(argv, cwd, env, (rows, cols))
            spawned.append(proc)
            return proc

        manager = TerminalManager(self.root,
                                  config or PortableConfig(agents=agents),
                                  spawn_factory=spawn)
        self.addCleanup(manager.close_all)
        self.spawned = spawned
        return manager

    async def test_distinct_cwd_gets_its_own_config_and_the_status_says_so(self) -> None:
        campus = self.box.tmp / "campus_lit"
        campus.mkdir(parents=True, exist_ok=True)
        manager = self._manager([{
            "id": "cli", "name": "CLI", "command": sys.executable,
            "args": ["--version"], "cwd": str(campus),
        }])

        await asyncio.sleep(0)
        manager.create_session("cli")

        self.assertEqual(Path(self.spawned[0].cwd).resolve(), campus.resolve())
        self.assertTrue((self.root / ".mcp.json").is_file())
        self.assertTrue((campus / ".mcp.json").is_file())
        workspace = manager.mcp_sync_status.get("workspace_sync")
        self.assertIsInstance(workspace, dict)
        self.assertTrue(workspace["ok"])
        self.assertEqual(workspace["path"], str(campus / ".mcp.json"))
        self.assertEqual(workspace["directory"], str(campus.resolve()))
        # 顶层形状不变：诊断接口只读这三个键。
        for key in ("ok", "written", "path", "server", "servers"):
            self.assertIn(key, manager.mcp_sync_status)

    async def test_same_cwd_keeps_the_old_status_shape(self) -> None:
        manager = self._manager([{
            "id": "cli", "name": "CLI", "command": sys.executable,
            "args": [], "cwd": str(self.root),
        }])
        await asyncio.sleep(0)
        manager.create_session("cli")
        self.assertNotIn("workspace_sync", manager.mcp_sync_status)
        self.assertTrue((self.root / ".mcp.json").is_file())

    async def test_workspace_config_still_points_at_the_portable_root(self) -> None:
        campus = self.box.tmp / "campus_lit"
        campus.mkdir(parents=True, exist_ok=True)
        (campus / ".mcp.json").write_text(json.dumps({
            "mcpServers": {"chrome-devtools": {"command": "npx", "args": ["x"]}},
        }), encoding="utf-8")
        manager = self._manager([{
            "id": "cli", "name": "CLI", "command": sys.executable,
            "args": [], "cwd": str(campus),
        }])
        await asyncio.sleep(0)
        manager.create_session("cli")
        payload = json.loads((campus / ".mcp.json").read_text(encoding="utf-8"))
        self.assertIn("chrome-devtools", payload["mcpServers"])
        entry = payload["mcpServers"]["litman"]
        self.assertIn(json.dumps(str(self.root))[1:-1],
                      json.dumps(entry, ensure_ascii=False))
        self.assertNotIn(json.dumps(str(campus))[1:-1],
                         json.dumps(entry, ensure_ascii=False))
        env = self.spawned[0].env
        self.assertEqual(Path(env["LITMAN_PORTABLE_ROOT"]).resolve(), self.root.resolve())


class PortableSyncScript(unittest.TestCase):
    """``.mcp.json`` 是用户数据：镜像升级不许覆盖、不许删除。"""

    def test_mcp_json_is_a_protected_file(self) -> None:
        text = _read(SYNC_PS1)
        self.assertIn("$ProtectedFiles", text)
        self.assertIn("'.mcp.json'", text)
        # 保护清单必须真的进 robocopy 参数，否则只是一句注释。
        self.assertIn("@('/XF')", text)
        self.assertIn("$ProtectedFiles", text.split("@('/XF')")[1][:80])


# --------------------------------------------------------------------------- #
# 2. 裁决：运行时契约（技能 + 生成的提示词）
# --------------------------------------------------------------------------- #


class AdjudicationRuntimeContract(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _read(SKILL)

    def test_runtime_contract_table_names_all_three_variables(self) -> None:
        self.assertIn("## Runtime contract (read this first)", self.text)
        for name in ("LITMAN_PORTABLE_ROOT", "LITMAN_CLI", "LITMAN_DISCOVERY_DIR"):
            self.assertIn("`%s`" % name, self.text)
        # 契约必须在正文最前面，比"什么时候用"更早。
        self.assertLess(self.text.index("Runtime contract"),
                        self.text.index("## 1. 什么时候用"))

    def test_cli_fallback_is_written_with_the_env_vars(self) -> None:
        self.assertIn(
            "& $env:LITMAN_CLI adjudicate-show --portable-root "
            "$env:LITMAN_PORTABLE_ROOT --batch-id <batch_id> --json", self.text)
        self.assertIn(
            "& $env:LITMAN_CLI adjudicate-submit --portable-root "
            "$env:LITMAN_PORTABLE_ROOT --file <path> --batch-id <batch_id> --json",
            self.text)

    def test_it_forbids_scanning_other_drives(self) -> None:
        self.assertIn("Never search other drives for `litman-cli.exe`", self.text)
        self.assertIn("不到别的盘符或备份目录里搜 `litman-cli.exe`", self.text)
        self.assertIn("不省略 `--portable-root`", self.text)

    def test_mcp_is_mentioned_before_the_cli_fallback(self) -> None:
        self.assertLess(self.text.index("litman_get_adjudication_batch"),
                        self.text.index("adjudicate-show"))

    def test_version_follows_the_release(self) -> None:
        header = self.text.split("---", 2)[1]
        self.assertIn("version: 4.5.0", header)


class GeneratedPromptContract(_Fixtures):
    """提示词是 Agent 唯一的说明书：它写错了，Agent 就一定跑错。"""

    def _prompt(self) -> dict:
        return adj.prepare_adjudication_batch(self.root, [
            {"row_id": "r0001", "confirmation_status": "review", "title": "T",
             "raw_citation": "c", "candidates": [{"doi": DOI_A, "title": "T"}]},
            {"row_id": "r0002", "confirmation_status": "not_found", "title": "U",
             "raw_citation": "d", "candidates": []},
        ], enrich_abstracts=False)

    def test_prompt_pins_the_env_contract(self) -> None:
        out = self._prompt()
        prompt = out["prompt"]
        self.assertIn("& $env:LITMAN_CLI adjudicate-show --portable-root "
                      "$env:LITMAN_PORTABLE_ROOT", prompt)
        self.assertIn("& $env:LITMAN_CLI adjudicate-submit --portable-root "
                      "$env:LITMAN_PORTABLE_ROOT", prompt)
        self.assertIn("$env:LITMAN_DISCOVERY_DIR", prompt)
        self.assertIn(out["batch_id"], prompt)

    def test_prompt_carries_the_request_path_and_the_no_scan_rule(self) -> None:
        out = self._prompt()
        prompt = out["prompt"]
        self.assertIn(out["request_path"], prompt)
        self.assertIn("不要到别的盘符或备份目录里搜 litman-cli.exe", prompt)

    def test_mcp_tool_names_stay_first(self) -> None:
        prompt = self._prompt()["prompt"]
        self.assertLess(prompt.index("litman_get_adjudication_batch"),
                        prompt.index("adjudicate-show"))
        self.assertLess(prompt.index("litman_submit_adjudication"),
                        prompt.index("adjudicate-submit"))


# --------------------------------------------------------------------------- #
# 3. Stage-3：放弃（SKIPPED）
# --------------------------------------------------------------------------- #


class _JobSeed(_Fixtures):
    """一个装着四种状态条目的作业：SUCCESS / FAILED / DOWNLOADED / 另一条 FAILED。"""

    def seed_job(self) -> dict:
        database = self.db()
        # 库与文件一起造：``collect_unresolved`` 只认"盘上确实有这个文件"的
        # SUCCESS。少了这一步，一条 SUCCESS 会以"文件已不在"的身份留在待补齐
        # 清单里——那是产品的正确行为，却是这个夹具的假象。
        self.seed_library()
        job = database.create_job("lib-a", "DOWNLOAD")
        ids = {
            "success": database.add_job_item(job, DOI_A),
            "failed": database.add_job_item(job, DOI_B),
            "review": database.add_job_item(job, "10.1/review"),
            "keyed": database.add_job_item(job, KEY_FP),
        }
        database.update_item_stage(ids["success"], "DONE", state="SUCCESS", verified=True)
        database.update_item_stage(ids["failed"], "FAIL", state="FAILED",
                                   error_code="E_PAYWALL")
        # ``NEED_REVIEW`` 是 Stage-3 清单上的「待人工」，在数据库里就是一条
        # DOWNLOADED：文件下来了但没通过校验，所以既不算成功也不算失败。
        database.update_item_stage(ids["review"], "REVIEW", state="DOWNLOADED")
        database.update_item_stage(ids["keyed"], "FAIL", state="FAILED",
                                   error_code="E_CAPTCHA")
        self.job_id = job
        self.ids = ids
        return ids


class CollectUnresolved(_JobSeed):
    def test_unresolved_rows_are_all_states_but_success_and_skipped(self) -> None:
        self.seed_job()
        database = self.db()
        collected = collect_unresolved(database, self.job_id)
        self.assertEqual(collected["unresolved_count"], 3)
        self.assertEqual(collected["success_rows"], 1)
        self.assertEqual(collected["skipped_rows"], 0)
        self.assertEqual(collected["total_items"], 4)

    def test_skipped_rows_are_excluded_and_counted(self) -> None:
        self.seed_job()
        database = self.db()
        database.dismiss_job_items(self.job_id, job_item_ids=[self.ids["failed"]])
        collected = collect_unresolved(database, self.job_id)
        self.assertEqual(collected["unresolved_count"], 2)
        self.assertEqual(collected["skipped_rows"], 1)
        self.assertEqual(collected["total_items"], 4, "总数是历史事实，不随放弃而缩小")
        self.assertNotIn(self.ids["failed"],
                         [item["job_item_id"] for item in collected["items"]])

    def test_export_manifest_reports_the_skipped_count(self) -> None:
        self.seed_job()
        database = self.db()
        database.dismiss_job_items(self.job_id, dois=[DOI_B])
        from litman.reporting import export_unresolved_manifest

        target = self.box.tmp / "unresolved.json"
        result = export_unresolved_manifest(database, self.job_id, target)
        self.assertEqual(result["skipped_rows"], 1)
        payload = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(payload["skipped_rows"], 1)
        self.assertEqual(payload["unresolved_count"], 2)


class DismissJobItems(_JobSeed):
    def test_empty_request_dismisses_nothing(self) -> None:
        self.seed_job()
        database = self.db()
        out = database.dismiss_job_items(self.job_id)
        self.assertEqual(out["dismissed"], 0)
        states = [row["state"] for row in database.list_job_items(self.job_id)]
        self.assertNotIn("SKIPPED", states)

    def test_by_job_item_ids(self) -> None:
        self.seed_job()
        database = self.db()
        out = database.dismiss_job_items(
            self.job_id, job_item_ids=[self.ids["review"], self.ids["keyed"]])
        self.assertEqual(out["dismissed"], 2)
        self.assertEqual(sorted(out["job_item_ids"]),
                         sorted([self.ids["review"], self.ids["keyed"]]))
        states = {row["id"]: row["state"] for row in database.list_job_items(self.job_id)}
        self.assertEqual(states[self.ids["review"]], "SKIPPED")
        self.assertEqual(states[self.ids["keyed"]], "SKIPPED")

    def test_by_doi_and_namespaced_key_case_insensitively(self) -> None:
        self.seed_job()
        database = self.db()
        out = database.dismiss_job_items(
            self.job_id, dois=[DOI_B.upper(), "FP:0123456789ABCDEF"])
        self.assertEqual(out["dismissed"], 2)
        states = {row["id"]: row["state"] for row in database.list_job_items(self.job_id)}
        self.assertEqual(states[self.ids["failed"]], "SKIPPED")
        self.assertEqual(states[self.ids["keyed"]], "SKIPPED")
        self.assertEqual(states[self.ids["success"]], "SUCCESS")
        self.assertEqual(states[self.ids["review"]], "DOWNLOADED")

    def test_success_is_never_downgraded(self) -> None:
        self.seed_job()
        database = self.db()
        database.dismiss_job_items(
            self.job_id, job_item_ids=[self.ids["success"]], dismiss_all=False)
        row = next(item for item in database.list_job_items(self.job_id)
                   if item["id"] == self.ids["success"])
        self.assertEqual(row["state"], "SUCCESS")

    def test_dismiss_all_only_touches_unfinished_rows(self) -> None:
        self.seed_job()
        database = self.db()
        out = database.dismiss_job_items(self.job_id, dismiss_all=True)
        self.assertEqual(out["dismissed"], 3)
        states = {row["id"]: row["state"] for row in database.list_job_items(self.job_id)}
        self.assertEqual(states[self.ids["success"]], "SUCCESS")
        for key in ("failed", "review", "keyed"):
            self.assertEqual(states[self.ids[key]], "SKIPPED")

    def test_audit_fields_and_works_survive(self) -> None:
        self.seed_job()
        database = self.db()
        before_works = database._conn.execute("SELECT COUNT(*) FROM works").fetchone()[0]
        before_code = next(item for item in database.list_job_items(self.job_id)
                           if item["id"] == self.ids["failed"])["error_code"]
        database.dismiss_job_items(self.job_id, job_item_ids=[self.ids["failed"]])
        row = next(item for item in database.list_job_items(self.job_id)
                   if item["id"] == self.ids["failed"])
        self.assertEqual(row["state"], "SKIPPED")
        self.assertEqual(row["error_code"], before_code, "审计线索不该被抹掉")
        self.assertEqual(
            database._conn.execute("SELECT COUNT(*) FROM works").fetchone()[0],
            before_works)

    def test_second_call_is_idempotent_and_does_not_count_again(self) -> None:
        self.seed_job()
        database = self.db()
        first = database.dismiss_job_items(
            self.job_id, job_item_ids=[self.ids["failed"]])
        second = database.dismiss_job_items(
            self.job_id, job_item_ids=[self.ids["failed"]])
        self.assertEqual(first["dismissed"], 1)
        self.assertEqual(second["dismissed"], 0)

    def test_it_never_deletes_anything(self) -> None:
        source = inspect.getsource(Database.dismiss_job_items)
        self.assertNotIn("DELETE", source.upper())
        self.assertNotIn("UPDATE works", source)
        self.assertNotIn("UPDATE work_files", source)
        self.assertNotIn("UPDATE files", source)
        self.assertNotIn("unlink", source)
        self.assertNotIn("rmtree", source)

    def test_unknown_job_id_dismisses_nothing(self) -> None:
        self.seed_job()
        database = self.db()
        out = database.dismiss_job_items(9999, dismiss_all=True)
        self.assertEqual(out["dismissed"], 0)


class DismissRoute(_JobSeed):
    """HTTP 层：三种形状 + 一个必须拒绝的空请求。

    响应体在事件循环里读完再返回——``TestClient`` 的响应一旦离开循环，
    ``await response.json()`` 就没有下一步可跑了。
    """

    def setUp(self) -> None:
        super().setUp()
        self.seed_job()
        # 路由自己开数据库连接，夹具必须先让位（否则 E_DB_LOCKED → 409）。
        self.release_db()

    def _post(self, *bodies: dict):
        from aiohttp.test_utils import TestClient, TestServer

        app = stage3_bridge.web.Application()
        stage3_bridge.add_routes(app, stage3_bridge.Stage3Bridge(self.root))

        async def run():
            client = TestClient(TestServer(app))
            await client.start_server()
            answers = []
            try:
                for body in bodies:
                    response = await client.post("/api/stage3/unresolved/dismiss",
                                                 json=body)
                    answers.append((response.status, await response.json()))
            finally:
                await client.close()
            return answers

        return asyncio.run(run())

    def test_the_route_is_mounted(self) -> None:
        app = stage3_bridge.web.Application()
        stage3_bridge.add_routes(app, stage3_bridge.Stage3Bridge(self.root))
        paths = {resource.canonical for resource in app.router.resources()}
        self.assertIn("/api/stage3/unresolved/dismiss", paths)

    def test_by_ids_returns_the_fresh_counts(self) -> None:
        [(status, body)] = self._post({"job_id": self.job_id,
                                       "job_item_ids": [self.ids["failed"]]})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["dismissed"], 1)
        self.assertEqual(body["unresolved_count"], 2)
        self.assertEqual(body["skipped_rows"], 1)
        self.assertEqual(body["job_id"], self.job_id)
        self.assertEqual(body["dismissed_ids"], [self.ids["failed"]])

    def test_by_dois_then_dismiss_all(self) -> None:
        first, second = self._post({"job_id": self.job_id, "dois": [DOI_B]},
                                   {"job_id": self.job_id, "dismiss_all": True})
        self.assertEqual(first[0], 200)
        self.assertEqual(first[1]["dismissed"], 1)
        self.assertEqual(first[1]["unresolved_count"], 2)
        self.assertEqual(second[0], 200)
        self.assertEqual(second[1]["dismissed"], 2)
        self.assertEqual(second[1]["unresolved_count"], 0)
        self.assertEqual(second[1]["skipped_rows"], 3)

    def test_empty_request_is_rejected_with_400(self) -> None:
        [(status, body)] = self._post({})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_BAD_INPUT")
        self.assertNotIn("SKIPPED", [row["state"] for row in
                                     self.db().list_job_items(self.job_id)])

    def test_blank_values_are_not_a_selection(self) -> None:
        [(status, body)] = self._post({"job_id": self.job_id,
                                       "dois": ["   ", ""],
                                       "job_item_ids": []})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_BAD_INPUT")

    def test_unknown_job_selector_is_a_400(self) -> None:
        [(status, body)] = self._post({"job_id": "not-a-number", "dismiss_all": True})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_JOB_SELECTOR")


class DismissWithoutJob(_Fixtures):
    def test_missing_job_answers_400_not_500(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer

        async def run():
            app = stage3_bridge.web.Application()
            stage3_bridge.add_routes(app, stage3_bridge.Stage3Bridge(self.root))
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                response = await client.post("/api/stage3/unresolved/dismiss",
                                             json={"dismiss_all": True})
                return response.status, await response.json()
            finally:
                await client.close()

        status, body = asyncio.run(run())
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_JOB_MISSING")


# --------------------------------------------------------------------------- #
# 4. 文献库批量支持：绝对路径 + Zotero 作用域
# --------------------------------------------------------------------------- #


class WorksPayloadPaths(_Fixtures):
    def setUp(self) -> None:
        super().setUp()
        self.seed_library()
        # ``_works_payload`` 内部走 ``short_readonly_db``，自己开连接。
        self.release_db()

    def test_works_carry_the_primary_absolute_path(self) -> None:
        payload = library_browse_api._works_payload(self.root, "lib-a", "", "all", 100, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["items"]), 3)
        for item in payload["items"]:
            self.assertTrue(str(item["primary_abs_path"]).startswith(str(self.lib)))
            self.assertEqual(len(item["files"]), 1)
            self.assertEqual(item["files"][0]["abs_path"], item["primary_abs_path"])
            self.assertTrue(Path(item["primary_abs_path"]).is_file())

    def test_state_filters_keep_the_same_shape(self) -> None:
        for state in ("present", "missing"):
            payload = library_browse_api._works_payload(self.root, "lib-a", "", state, 100, 0)
            self.assertTrue(payload["ok"])
            for item in payload["items"]:
                self.assertIn("primary_abs_path", item)
                self.assertIn("abs_path", item["files"][0])

    def test_missing_primary_falls_back_to_a_present_duplicate(self) -> None:
        database = self.db()
        ghost = self.lib / "ghost.pdf"
        ghost.write_bytes(b"%PDF-1.4\n")
        file_id = database.upsert_file(library_id="lib-a", rel_path=ghost.name,
                                       size_bytes=ghost.stat().st_size, sha256="d" * 64)
        database.link_work_file(self.work_a, file_id, "lib-a")
        ghost.unlink()
        self.release_db()

        payload = library_browse_api._works_payload(self.root, "lib-a", "", "all", 100, 0)
        entry = next(item for item in payload["items"] if item["work_id"] == self.work_a)
        self.assertEqual(len(entry["files"]), 2)
        self.assertFalse(
            any(file["exists"] and not Path(file["abs_path"]).is_file()
                for file in entry["files"]))
        self.assertTrue(Path(entry["primary_abs_path"]).is_file(),
                        "选择快照必须指向真实存在的文件")

    def test_browse_files_carry_an_absolute_path(self) -> None:
        status, body = library_browse_api._browse_payload(self.root, "lib-a", "")
        self.assertEqual(status, 200)
        self.assertTrue(body["files"])
        for item in body["files"]:
            self.assertIn("abs_path", item)
            self.assertTrue(Path(item["abs_path"]).is_file())
            self.assertTrue(item["abs_path"].startswith(str(self.lib)))


class ZoteroScoping(_Fixtures):
    """``work_ids`` 给了就只导出这些；不给仍然是整库（旧行为不变）。"""

    class _FakeZotero:
        def __init__(self) -> None:
            self.exported: list = []
            self.pushed: list = []

        def export(self, works, library_id, fmt, incremental_only):
            self.exported = [int(work["work_id"]) for work in works]
            return {"ok": True, "exported": len(works), "skipped_existing": 0,
                    "output_path": str(Path(tempfile.gettempdir()) / "out.bib"),
                    "format": fmt}

        def push(self, works):
            self.pushed = [int(work["work_id"]) for work in works]
            return {"ok": True, "pushed": len(works)}

    def setUp(self) -> None:
        super().setUp()
        self.seed_library()
        self.release_db()
        self.service = self._FakeZotero()

    def _run(self, path: str, body: dict) -> dict:
        from aiohttp.test_utils import TestClient, TestServer

        from litman.server import zotero_api

        async def run():
            app = zotero_api.web.Application()
            zotero_api.add_routes(app, self.root)
            app[zotero_api.ZOTERO] = self.service
            client = TestClient(TestServer(app))
            await client.start_server()
            try:
                response = await client.post(path, json=body)
                return response.status, await response.json()
            finally:
                await client.close()

        return asyncio.run(run())

    def test_export_without_work_ids_is_still_whole_library(self) -> None:
        status, body = self._run("/api/zotero/export", {"library_id": "lib-a"})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(sorted(self.service.exported),
                         sorted([self.work_a, self.work_b, self.work_c]))

    def test_export_with_work_ids_exports_only_the_selection(self) -> None:
        status, body = self._run("/api/zotero/export",
                                 {"library_id": "lib-a", "work_ids": [self.work_b]})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(self.service.exported, [self.work_b])

    def test_push_with_work_ids_pushes_only_the_selection(self) -> None:
        status, body = self._run("/api/zotero/push",
                                 {"library_id": "lib-a",
                                  "work_ids": [self.work_a, self.work_c]})
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(sorted(self.service.pushed), sorted([self.work_a, self.work_c]))

    def test_push_still_refuses_an_empty_selection(self) -> None:
        status, body = self._run("/api/zotero/push", {"library_id": "lib-a", "work_ids": []})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_ZOTERO_NO_SELECTION")


# --------------------------------------------------------------------------- #
# 5. 前端契约
# --------------------------------------------------------------------------- #


class AcquirePageDismissContract(unittest.TestCase):
    def setUp(self) -> None:
        self.page = read_page_source(UI_ACQUIRE)
        self.api = _read(UI_API)
        self.types = read_types(UI_TYPES)
        self.en = _read(UI_EN)

    def test_api_and_types_gained_the_call(self) -> None:
        self.assertIn("/api/stage3/unresolved/dismiss", self.api)
        self.assertIn("dismissUnresolved", self.api)
        self.assertIn("export interface Stage3DismissPayload", self.types)
        self.assertIn("skipped_rows?: number;", self.types)

    def test_page_has_row_checkboxes_and_a_header_select_all(self) -> None:
        self.assertIn("className=\"row-check\"", self.page)
        self.assertIn("indeterminate", self.page)
        self.assertIn("toggleDismissAll", self.page)
        self.assertIn("selectableIds", self.page)

    def test_page_has_row_action_and_context_menu_entry(self) -> None:
        self.assertIn("从待补齐列表移除", self.page)
        self.assertIn("unresolvedMenu", self.page)
        self.assertIn("ContextMenu", self.page)

    def test_page_has_batch_actions_and_two_step_confirmation(self) -> None:
        self.assertIn("移除已选 ({n})", self.page)
        self.assertIn("清空未完成", self.page)
        self.assertIn("确认清空", self.page)
        self.assertIn("confirmClear", self.page)
        # 不用 window.confirm()：打包后的 WebView 里它会阻塞渲染线程，弹窗背后
        # 的页面看起来像死机。（注释里可以提到这个名字，调用不行。）
        self.assertNotIn("window.confirm(", self.page)

    def test_page_refreshes_counts_from_the_response(self) -> None:
        self.assertIn("payload.unresolved_count", self.page)
        self.assertIn("payload.skipped_rows", self.page)
        self.assertIn("已放弃", self.page)

    def test_english_dictionary_covers_the_new_strings(self) -> None:
        for key in ("已放弃", "移除已选 ({n})", "清空未完成", "确认清空",
                    "从待补齐列表移除", "全选当前筛选的 {n} 条",
                    "已移除 {n} 条未完成 · 剩余 {m} 条"):
            self.assertIn('"%s"' % key, self.en)


class LibraryPageBatchContract(unittest.TestCase):
    def setUp(self) -> None:
        self.page = read_page_source(UI_LIBRARY)
        self.app = _read(UI_APP)
        self.discover = read_page_source(UI_DISCOVER)
        self.en = _read(UI_EN)

    def test_dual_mode_selection_uses_modifier_keys(self) -> None:
        self.assertIn("ctrlKey", self.page)
        self.assertIn("metaKey", self.page)
        self.assertIn("shiftKey", self.page)
        # 两个视图各有一个点击入口，且都在同一份文件里。
        self.assertIn("handleWorkClick", self.page)
        self.assertIn("handleFileClick", self.page)

    def test_explicit_checkbox_mode_exists_in_both_views(self) -> None:
        self.assertIn("multiSelect", self.page)
        self.assertIn("全选本页", self.page)
        self.assertIn("取消全选本页", self.page)
        self.assertIn("退出多选", self.page)
        self.assertIn("row-check", self.page)

    def test_selection_is_keyed_by_work_id_and_survives_paging(self) -> None:
        self.assertIn("pickedWorks", self.page)
        self.assertIn("Map<number, SelectedWork>", self.page)
        # 只在换库与「清空已选」时重置。
        self.assertIn("clearSelection", self.page)
        self.assertIn("setPickedWorks(new Map())", self.page)

    def test_batch_bar_thresholds(self) -> None:
        self.assertIn("selectedCount >= 2", self.page)
        self.assertIn("multiSelect && selectedCount >= 1", self.page)

    def test_all_four_batch_actions_exist(self) -> None:
        for needle in ("批量复制路径", "送去「发现与导入」批量解析",
                       "批量复制 DOI", "批量导入到 Zotero", "清空已选"):
            self.assertIn(needle, self.page)
        # V4.3-W34 更新：这一条原本断言 `MAX_BATCH_FILES = 50`。**为什么过时了**——
        # Wave 33A 已把后端 `orchestrator.MAX_BATCH_FILES` 从 50 提到 2000
        # （见 `tests/test_v3_wave23.py` 与 `tests/test_v4_wave33a_discovery_sessions.py`
        # 的同名断言），前端这个闸门的作用是"与后端同一个上限"，后端抬了它就该抬，
        # 否则旧的前端墙会比后端更早把用户挡住。断言保护的意图（批量交接有一条
        # 显式的条数闸门）没有变，只是数值跟着后端走。
        self.assertIn("MAX_BATCH_FILES = 2000", self.page)
        # Zotero 实时直推的 50 篇上限与 OpenAlex「50 条/批」是另外两件事，必须原样保留。
        self.assertIn("实时直推一次最多 50 篇", self.page)
        self.assertIn("OpenAlex 50 条/批", self.page)

    def test_zotero_scope_is_applied_to_both_paths(self) -> None:
        self.assertIn("zoteroScope", self.page)
        self.assertIn("work_ids: zoteroScope", self.page)

    def test_handoff_goes_through_app(self) -> None:
        self.assertIn("onSendToDiscover", self.page)
        self.assertIn("sendToDiscover", self.app)
        self.assertIn("onSendToDiscover={sendToDiscover}", self.app)
        self.assertIn("discoverHandoff", self.app)
        self.assertIn("handoff", self.discover)
        self.assertIn("onHandoffConsumed", self.discover)
        self.assertIn("stagePaths(handoff.paths)", self.discover)

    def test_there_is_no_batch_delete_action(self) -> None:
        for forbidden in ("批量删除", "删除所选", "batch_delete", "batch-delete",
                          "/api/library/files/delete"):
            self.assertNotIn(forbidden, self.page)
        # 库里唯一的删除按钮仍然是「取消登记」，且它不发 DELETE 请求到文件接口。
        self.assertIn("删除库（取消登记）", self.page)
        self.assertNotIn("api.remove(", self.page)

    def test_english_dictionary_covers_the_batch_actions(self) -> None:
        for key in ("多选", "退出多选", "全选本页", "取消全选本页", "已选 {n} 项",
                    "清空已选", "批量复制路径", "送去「发现与导入」批量解析",
                    "批量复制 DOI", "批量导入到 Zotero"):
            self.assertIn('"%s"' % key, self.en)


class CssCeiling(unittest.TestCase):
    """Wave 13 的天花板：每张样式表都要严格低于 700 行。

    Wave 25 新增的多选/批量条样式必须落在 ``controls.css`` / ``pipeline.css``，
    不能挤进已经 695 行的 ``library.css``。这条测试同时守"没超线"和"没放错文件"。
    """

    def test_every_stylesheet_stays_under_700_lines(self) -> None:
        for path in sorted(UI_STYLES.glob("*.css")):
            lines = len(_read(path).splitlines())
            self.assertLess(lines, 700, "%s 有 %d 行" % (path.name, lines))

    def test_new_batch_styles_live_in_the_agreed_files(self) -> None:
        controls = _read(UI_STYLES / "controls.css")
        library = _read(UI_STYLES / "library.css")
        self.assertIn(".batch-bar", controls)
        self.assertIn(".table .c-check", controls)
        self.assertIn(".row-check", controls)
        for selector in (".batch-bar", ".c-check", ".row-check"):
            self.assertNotIn(selector, library,
                             "%s 不该回到 library.css：它只剩不到 5 行余量" % selector)
        self.assertLess(len(controls.splitlines()), 700)


# --------------------------------------------------------------------------- #
# 6. 版本与红线
# --------------------------------------------------------------------------- #


class Version(unittest.TestCase):
    def test_three_places_agree_on_four_zero_zero(self) -> None:
        self.assertEqual(litman.__version__, "4.5.0")
        project = tomllib.loads(_read(REPO / "pyproject.toml"))
        self.assertEqual(project["project"]["version"], "4.5.0")
        self.assertIn("v4.0", project["project"]["description"])
        self.assertEqual(json.loads(_read(UI_PKG))["version"], "4.5.0")

    def test_skill_version_follows(self) -> None:
        self.assertIn("version: 4.5.0", _read(SKILL).split("---", 2)[1])

    def test_old_release_is_gone_from_the_packaging_assertion(self) -> None:
        text = _read(REPO / "tests" / "test_v30_m4_packaging_release.py")
        self.assertIn('"4.5.0"', text)
        self.assertNotIn('"3.6.0"', text)


class NoPrivatePathLeaks(unittest.TestCase):
    """红线：本波改动的文本里不许出现任何本机个人路径。"""

    def test_sources_are_clean(self) -> None:
        targets = [ADJ_SRC, BROWSE_API, STAGE3, PTY, DB_SRC, EXPORTER, SKILL,
                   UI_APP, UI_API, UI_TYPES, UI_EN, UI_ACQUIRE, UI_LIBRARY,
                   UI_DISCOVER, UI_STYLES / "controls.css", SYNC_PS1, SYNC_WEB_PS1]
        for path in targets:
            text = read_page_source(path)
            for pattern in LEAK_PATTERNS:
                self.assertNotIn(pattern, text, "%s contains %s" % (path.name, pattern))

    def test_tests_themselves_are_clean(self) -> None:
        text = _read(Path(__file__))
        for pattern in LEAK_PATTERNS:
            self.assertNotIn(pattern, text)


if __name__ == "__main__":
    unittest.main()
