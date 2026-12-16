"""V3.4 Wave 21：纯标准库 stdio MCP Server、locate_pdf、便携自动接入与技能协同。

这一波只有一个"新东西"（MCP），但它同时踩在三条红线上，所以验收的重点是
**边界**而不是"接口通了"：

1. **零新增依赖。** ``litman/mcp`` 只许 import 标准库与本仓库模块：便携 EXE
   的体积不能为四行 JSON-RPC 协议多背一个 ``pydantic``/``starlette``。测试直接
   解析这三个源文件的 AST，把"以后随手 import 一个大包"挡在门外。
2. **stdout 洁癖。** 握手、调用、错误、未知方法全跑一遍，断言 stdout 的每一行
   都是合法 JSON-RPC 帧（没有 banner、没有空行、没有 traceback）。
3. **永久安全禁区。** ``tools/list`` 必须有且只有 17 个工具，且绝不出现
   apply / delete / scihub / move / overwrite 这类入口；归档只能走
   ``archive_verified``，Zotero 只读，``.mcp.json`` 损坏时原文件一个字节都不改。

全程离线：没有子进程、没有 socket、没有真实 Zotero、没有真实下载器。
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp import ClientSession  # noqa: E402

# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402

import litman  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.db.database import compute_work_fingerprint  # noqa: E402
from litman.mcp import config_sync  # noqa: E402
from litman.mcp.server import MCPServer  # noqa: E402
from litman.mcp.tools import (  # noqa: E402
    FORBIDDEN_TOOL_HINTS,
    TOOL_MAP,
    ToolContext,
    ToolError,
)
from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402

MCP_DIR = SRC / "litman" / "mcp"
CLI = SRC / "litman" / "cli.py"
PTY = SRC / "litman" / "server" / "pty_manager.py"
APP = SRC / "litman" / "server" / "app.py"
SYNC_PS1 = REPO / "tools" / "sync_portable_dist.ps1"
SKILL_DISCOVERY = REPO / "skills" / "literature-discovery" / "SKILL.md"
SKILL_CAMPUS = REPO / "skills" / "campus-literature-download" / "SKILL.md"
UI_API = REPO / "ui" / "src" / "api.ts"
UI_TYPES = REPO / "ui" / "src" / "types.ts"
UI_EN = REPO / "ui" / "src" / "i18n" / "en.ts"
UI_SETTINGS = REPO / "ui" / "src" / "pages" / "SettingsShell.tsx"
UI_HELP = REPO / "ui" / "src" / "pages" / "HelpPage.tsx"
UI_CARD = REPO / "ui" / "src" / "components" / "McpCard.tsx"

EXPECTED_TOOLS = (
    "litman_list_libraries",
    "litman_search_works",
    "litman_locate_pdf",
    "litman_get_work",
    "litman_get_unresolved",
    "litman_zotero_status",
    "litman_zotero_scan_missing",
    "litman_import_candidates",
    "litman_run_oa_download",
    "litman_archive_staging",
    "litman_zotero_export",
    "litman_zotero_push",
    "litman_get_adjudication_batch",
    "litman_submit_adjudication",
    # Wave 54：AI 检索闭环三工具（读简报 / L1 快检 / 提交验真）。
    "litman_get_search_brief",
    "litman_search_academic",
    "litman_submit_search_result",
)

#: 开发机个人路径由片段拼出，仓库本身也就扫不到完整个人路径。
LEAK_PATTERNS = (
    "C:" + "\\" + "Users" + "\\" + "Me" + "teor",
    "C:/" + "Users" + "/" + "Me" + "teor",
    "E:" + "\\" + "Soft" + "wares",
    "F:" + "\\" + "Papers" + "Back",
    "__" + "Matters" + "__",
)


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


class _Portable:
    """一个最小可用的 portable root + library + works（造完就释放写锁）。"""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.root = base / "portable"
        self.root.mkdir(parents=True, exist_ok=True)
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.library = base / "library"
        self.library.mkdir(parents=True, exist_ok=True)
        database = Database(self.root)
        try:
            database.register_library("main", "Main", str(self.library))
            self.fingerprint_key = self._seed(database)
        finally:
            database.close()

    def _work(self, database, *, doi, title, rel, family="Smith", year=2021,
              authors=None, journal="Journal of Relays", abstract="", language="en",
              external_ids=None, validated="VERIFIED") -> int:
        path = self.library / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake test payload\n")
        stat = path.stat()
        work_id = database.upsert_work(
            doi=doi, title=title, first_author_family=family, year=year,
            abstract=abstract, language=language, external_ids=external_ids,
            bib={"authors": list(authors or ["Alice Smith"]), "journal": journal})
        file_id = database.upsert_file(
            library_id="main", rel_path=rel, size_bytes=stat.st_size,
            sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            mtime_ns=stat.st_mtime_ns, tech_state=validated,
            validator_version="test")
        database.link_work_file(work_id, file_id, "main", is_primary=True)
        return work_id

    def _seed(self, database) -> str:
        self.doi_work = self._work(
            database, doi="10.1000/relay.2021.7", title="Relay Networks in Practice",
            rel="Relay Networks in Practice.pdf", year=2021,
            abstract="A field study of relay networks.", authors=["Alice Smith", "Bob Lee"])
        self.cstr_work = self._work(
            database, doi=None, title="中继网络可靠传输研究", rel="中继网络可靠传输研究.pdf",
            family="Zhang", year=2022, authors=["张三"], journal="通信学报",
            abstract="中继网络的可靠性分析。", language="zh",
            external_ids={"cstr": "32123.14.abc"})
        self.fp_work = self._work(
            database, doi=None, title="Untitled Working Paper", rel="Untitled Working Paper.pdf",
            family="Li", year=2020, authors=["李四"], journal="工作论文")
        row = database._conn.execute(
            "SELECT fingerprint FROM works WHERE id = ?", (self.fp_work,)).fetchone()
        return str(row["fingerprint"])

    @property
    def fp_key(self) -> str:
        return "fp:%s" % self.fingerprint_key

    def key_for(self, work_id: int) -> str:
        database = Database(self.root)
        try:
            row = database._conn.execute(
                "SELECT doi FROM works WHERE id = ?", (work_id,)).fetchone()
            return str(row["doi"] or "")
        finally:
            database.close()


class _FakeStatus:
    def to_dict(self) -> dict:
        return {"installed": True, "running": False, "version": "7.0.15",
                "exe_path": "zotero.exe", "data_dir": "AppData/Zotero",
                "base_attachment_path": ""}


class _FakeZotero:
    """替身：不探测注册表、不读 sqlite、不发 HTTP。"""

    def __init__(self) -> None:
        self.calls: list = []

    def detect(self):
        self.calls.append("detect")
        return _FakeStatus()

    def alignment(self, roots):
        self.calls.append(("alignment", list(roots)))
        return {"ok": True, "base_attachment_path": "", "roots": list(roots),
                "aligned": True, "advice": []}

    def scan_missing_pdfs(self, collection_key=None):
        self.calls.append(("scan", collection_key))
        return {"source": "sqlite", "scanned": 5, "total": 2, "no_pdf_count": 1,
                "broken_link_count": 1, "collections": [], "truncated": False,
                "items": [{"item_key": "AAAA1111", "title": "One", "missing_reason": "no_pdf"},
                          {"item_key": "BBBB2222", "title": "Two", "missing_reason": "broken_link"}]}

    def export(self, works, *, library_id, fmt="bib", incremental_only=True,
               output_path=None):
        self.calls.append(("export", library_id, fmt, incremental_only))
        return {"ok": True, "format": fmt, "output_path": output_path or "reports/x.%s" % fmt,
                "exported": len(works), "skipped_existing": 0,
                "total_candidates": len(works), "with_pdf": 0}

    def push(self, works):
        self.calls.append(("push", len(works)))
        return {"ok": True, "pushed": len(works), "with_pdf": 0}


def _ctx(portable: _Portable, *, zotero=None, runner=None) -> ToolContext:
    return ToolContext(portable.root, config=PortableConfig(),
                       zotero_service=zotero, oa_runner=runner)


def _grid_close_index(text: str) -> int:
    """Index just past the ``</div>`` that closes ``.settings-grid``."""
    import re

    start = text.index('<div className="settings-grid">')
    depth = 0
    for match in re.finditer(r"<div\b|</div>", text[start:]):
        depth += 1 if match.group(0) != "</div>" else -1
        if depth == 0:
            return start + match.end()
    raise AssertionError("settings-grid never closes")


def _call(name: str, arguments: dict, ctx: ToolContext) -> dict:
    return TOOL_MAP[name].handler(ctx, arguments)


def _rpc_server(portable_root: Path, ctx: ToolContext | None = None):
    stdin = io.StringIO()
    stdout = io.StringIO()
    stderr = io.StringIO()
    server = MCPServer(portable_root, stdin=stdin, stdout=stdout, stderr=stderr,
                       context=ctx)
    return server, stdin, stdout, stderr


# --------------------------------------------------------------------------- #
# 1. 纯标准库 / 协议契约
# --------------------------------------------------------------------------- #


class StdlibOnly(unittest.TestCase):
    """``litman/mcp`` 的 import 图必须只落在标准库和本仓库模块上。"""

    ALLOWED = {"__future__", "contextlib", "dataclasses", "io", "json", "os",
               "pathlib", "sys", "typing", "litman"}

    def test_no_third_party_imports(self):
        offenders = []
        for path in sorted(MCP_DIR.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        if root not in self.ALLOWED:
                            offenders.append((path.name, alias.name))
                elif isinstance(node, ast.ImportFrom):
                    if node.level:  # relative → litman
                        continue
                    root = (node.module or "").split(".")[0]
                    if root and root not in self.ALLOWED:
                        offenders.append((path.name, node.module))
        self.assertEqual(offenders, [], "MCP server gained a third-party dependency")


class Handshake(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.portable = _Portable(Path(self._tmp.name))
        self.ctx = _ctx(self.portable)
        self.server, self.stdin, self.stdout, self.stderr = _rpc_server(
            self.portable.root, self.ctx)

    def test_initialize_speaks_both_protocol_versions(self):
        for version in ("2025-03-26", "2024-11-05"):
            reply = self.server.handle_line(json.dumps({
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": version}}))
            self.assertEqual(reply["jsonrpc"], "2.0")
            self.assertEqual(reply["id"], 1)
            result = reply["result"]
            self.assertEqual(result["protocolVersion"], version)
            self.assertEqual(result["capabilities"], {"tools": {"listChanged": False}})
            self.assertEqual(result["serverInfo"]["name"], "literature-manager")
            self.assertEqual(result["serverInfo"]["version"], litman.__version__)

    def test_unknown_protocol_version_falls_back_not_fails(self):
        reply = self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"}}))
        self.assertEqual(reply["result"]["protocolVersion"], "2025-03-26")

    def test_notifications_get_no_reply(self):
        self.assertIsNone(self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "method": "notifications/initialized"})))
        self.assertIsNone(self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": 1}})))

    def test_ping(self):
        reply = self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 7, "method": "ping"}))
        self.assertEqual(reply["result"], {})

    def test_tools_list_exposes_exactly_seventeen(self):
        reply = self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 3, "method": "tools/list"}))
        tools = reply["result"]["tools"]
        names = [tool["name"] for tool in tools]
        self.assertEqual(sorted(names), sorted(EXPECTED_TOOLS))
        self.assertEqual(len(tools), 17)
        for tool in tools:
            self.assertTrue(tool["description"].strip())
            self.assertEqual(tool["inputSchema"]["type"], "object")
            self.assertFalse(tool["annotations"]["destructiveHint"])

    def test_no_destructive_tool_is_reachable(self):
        reply = self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 4, "method": "tools/list"}))
        names = " ".join(tool["name"].casefold() for tool in reply["result"]["tools"])
        for hint in FORBIDDEN_TOOL_HINTS:
            self.assertNotIn(hint, names)

    def test_unknown_method_is_minus_32601(self):
        reply = self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 5, "method": "resources/list"}))
        self.assertEqual(reply["error"]["code"], -32601)
        self.assertIn("resources/list", reply["error"]["message"])

    def test_broken_json_is_minus_32700(self):
        reply = self.server.handle_line("{not json")
        self.assertEqual(reply["error"]["code"], -32700)
        self.assertIsNone(reply["id"])

    def test_unknown_tool_is_minus_32602(self):
        reply = self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "litman_apply_plan", "arguments": {}}}))
        self.assertEqual(reply["error"]["code"], -32602)
        self.assertIn("litman_apply_plan", reply["error"]["message"])

    def test_tool_failure_is_an_iserror_result_not_a_crash(self):
        reply = self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 8, "method": "tools/call",
            "params": {"name": "litman_locate_pdf", "arguments": {}}}))
        result = reply["result"]
        self.assertTrue(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["error"], "E_IDENTITY_REQUIRED")
        self.assertEqual(result["structuredContent"]["error"], "E_IDENTITY_REQUIRED")
        # 服务器仍然活着：下一帧正常回答。
        self.assertEqual(self.server.handle_line(json.dumps({
            "jsonrpc": "2.0", "id": 9, "method": "ping"}))["result"], {})

    def test_stdout_is_frames_only(self):
        frames = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "litman_list_libraries", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 5, "method": "nope"},
            "garbage",
        ]
        self.stdin.seek(0)
        self.stdin.truncate(0)
        self.stdin.write("\n".join(
            frame if isinstance(frame, str) else json.dumps(frame)
            for frame in frames) + "\n")
        self.stdin.seek(0)
        self.assertEqual(self.server.serve_forever(), 0)
        lines = self.stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 6, "每条请求恰好一帧回答（通知不回包）")
        for line in lines:
            payload = json.loads(line)  # 任何非 JSON 行都会在这炸
            self.assertEqual(payload["jsonrpc"], "2.0")

    def test_serve_forever_after_close(self):
        self.stdin.seek(0)
        self.stdin.truncate(0)
        self.stdin.seek(0)
        self.assertEqual(self.server.serve_forever(), 0)


# --------------------------------------------------------------------------- #
# 2. .mcp.json 非破坏性合并
# --------------------------------------------------------------------------- #


class ConfigSync(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"
        self.root.mkdir()

    def test_packaged_entry_points_at_litman_cli_exe(self):
        exe = self.root / "litman-cli.exe"
        exe.write_bytes(b"MZ")
        entry = config_sync.build_mcp_server_entry(self.root)
        self.assertEqual(Path(entry["command"]), exe)
        self.assertEqual(entry["args"], ["mcp", "--portable-root", str(self.root)])

    def test_source_entry_uses_python_module_form(self):
        entry = config_sync.build_mcp_server_entry(self.root)
        self.assertEqual(Path(entry["command"]).name, Path(sys.executable).name)
        self.assertEqual(entry["args"][:2], ["-m", "litman.cli"])
        self.assertIn("mcp", entry["args"])
        self.assertIn(str(self.root), entry["args"])

    def test_merge_preserves_other_servers_and_top_level_keys(self):
        path = self.root / ".mcp.json"
        original = {"mcpServers": {"github": {"command": "gh-mcp", "args": ["serve"]}},
                    "customTopLevel": {"keep": True}}
        path.write_text(json.dumps(original), encoding="utf-8")
        result = config_sync.sync_mcp_config(self.root)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["written"])
        merged = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(merged["mcpServers"]["github"],
                         {"command": "gh-mcp", "args": ["serve"]})
        self.assertEqual(merged["customTopLevel"], {"keep": True})
        self.assertIn("litman", merged["mcpServers"])
        self.assertEqual(result["servers"], ["github", "litman"])

    def test_second_sync_is_a_no_op(self):
        first = config_sync.sync_mcp_config(self.root)
        self.assertTrue(first["written"])
        before = (self.root / ".mcp.json").read_bytes()
        second = config_sync.sync_mcp_config(self.root)
        self.assertFalse(second["written"])
        self.assertTrue(second["ok"])
        self.assertEqual((self.root / ".mcp.json").read_bytes(), before)

    def test_corrupt_json_is_never_overwritten(self):
        path = self.root / ".mcp.json"
        broken = b'{"mcpServers": {"litman": '
        path.write_bytes(broken)
        result = config_sync.sync_mcp_config(self.root)
        self.assertFalse(result["ok"])
        self.assertFalse(result["written"])
        self.assertEqual(result["error"], "E_MCP_CONFIG_CORRUPT")
        self.assertEqual(path.read_bytes(), broken, "损坏的配置被覆盖了")

    def test_non_object_mcp_servers_is_refused(self):
        path = self.root / ".mcp.json"
        original = b'{"mcpServers": ["not", "an", "object"]}'
        path.write_bytes(original)
        result = config_sync.sync_mcp_config(self.root)
        self.assertFalse(result["ok"])
        self.assertFalse(result["written"])
        self.assertEqual(result["error"], "E_MCP_CONFIG_SHAPE")
        self.assertEqual(path.read_bytes(), original)

    def test_config_json_is_paste_ready_and_keeps_user_servers(self):
        (self.root / ".mcp.json").write_text(json.dumps({
            "mcpServers": {"other": {"command": "other-mcp", "args": []}}}),
            encoding="utf-8")
        text = config_sync.config_json(self.root)
        payload = json.loads(text)
        self.assertEqual(sorted(payload["mcpServers"]), ["litman", "other"])

    def test_missing_file_reads_as_empty_but_ok(self):
        report = config_sync.read_mcp_config(self.root)
        self.assertFalse(report["exists"])
        self.assertTrue(report["ok"])
        self.assertEqual(report["payload"], {})


# --------------------------------------------------------------------------- #
# 3. 17 个工具逐一离线验证
# --------------------------------------------------------------------------- #


class Tools(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.portable = _Portable(Path(self._tmp.name))
        self.zotero = _FakeZotero()
        self.ctx = _ctx(self.portable, zotero=self.zotero)

    # -- 只读 ------------------------------------------------------------

    def test_list_libraries(self):
        payload = _call("litman_list_libraries", {}, self.ctx)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 1)
        library = payload["libraries"][0]
        self.assertEqual(library["id"], "main")
        self.assertEqual(library["work_count"], 3)
        self.assertEqual(library["file_count"], 3)
        self.assertEqual(Path(library["root_path"]), self.portable.library)

    def test_search_works_by_title_and_doi(self):
        payload = _call("litman_search_works", {"query": "relay"}, self.ctx)
        self.assertTrue(payload["ok"])
        self.assertGreaterEqual(payload["count"], 1)
        item = next(entry for entry in payload["items"] if entry["doi"])
        self.assertEqual(item["doi"], "10.1000/relay.2021.7")
        self.assertTrue(item["has_pdf"])
        self.assertEqual(item["work_key"], "10.1000/relay.2021.7")

        by_doi = _call("litman_search_works", {"query": "10.1000/relay"}, self.ctx)
        self.assertTrue(any(entry["doi"] == "10.1000/relay.2021.7"
                            for entry in by_doi["items"]))

    def test_search_works_finds_chinese_and_respects_hard_cap(self):
        payload = _call("litman_search_works", {"query": "中继网络"}, self.ctx)
        self.assertTrue(any(entry["work_key"] == "cstr:32123.14.abc"
                            for entry in payload["items"]))
        capped = _call("litman_search_works", {"query": "中继", "limit": 999},
                       self.ctx)
        self.assertLessEqual(capped["limit"], 50)

    def test_search_requires_query_and_known_library(self):
        with self.assertRaises(ToolError) as caught:
            _call("litman_search_works", {"query": "  "}, self.ctx)
        self.assertEqual(caught.exception.code, "E_QUERY_REQUIRED")
        with self.assertRaises(ToolError) as caught:
            _call("litman_search_works", {"query": "x", "library_id": "nope"},
                  self.ctx)
        self.assertEqual(caught.exception.code, "E_LIBRARY_MISSING")

    def test_locate_pdf_by_doi(self):
        payload = _call("litman_locate_pdf", {"doi": "10.1000/RELAY.2021.7"},
                        self.ctx)
        self.assertTrue(payload["found"])
        self.assertEqual(payload["count"], 1)
        match = payload["matches"][0]
        expected = self.portable.library / "Relay Networks in Practice.pdf"
        self.assertEqual(Path(match["pdf_path"]), expected)
        self.assertTrue(match["exists"])
        self.assertEqual(match["size_bytes"], expected.stat().st_size)
        self.assertEqual(match["library_id"], "main")
        self.assertEqual(match["library_name"], "Main")
        self.assertIn("relay networks", match["abstract"].casefold())
        self.assertEqual(match["year"], 2021)

    def test_locate_pdf_by_cstr_key(self):
        payload = _call("litman_locate_pdf", {"work_key": "cstr:32123.14.abc"},
                        self.ctx)
        self.assertTrue(payload["found"])
        match = payload["matches"][0]
        self.assertEqual(match["title"], "中继网络可靠传输研究")
        self.assertEqual(match["language"], "zh")
        self.assertTrue(match["exists"])
        self.assertTrue(match["pdf_path"].endswith("中继网络可靠传输研究.pdf"))

    def test_locate_pdf_by_fingerprint_key(self):
        payload = _call("litman_locate_pdf", {"work_key": self.portable.fp_key},
                        self.ctx)
        self.assertTrue(payload["found"])
        self.assertEqual(payload["matches"][0]["work_id"], self.portable.fp_work)

    def test_locate_pdf_by_fuzzy_title(self):
        payload = _call("litman_locate_pdf", {"title": "relay networks"}, self.ctx)
        self.assertTrue(payload["found"])
        self.assertEqual(payload["matches"][0]["doi"], "10.1000/relay.2021.7")

    def test_locate_pdf_by_work_id_and_library_scope(self):
        payload = _call("litman_locate_pdf",
                        {"work_id": self.portable.cstr_work, "library_id": "main"},
                        self.ctx)
        self.assertTrue(payload["found"])
        # 未知库是参数错误，不是"没找到"——否则调用方会以为论文不在库里。
        with self.assertRaises(ToolError) as caught:
            _call("litman_locate_pdf",
                  {"work_id": self.portable.cstr_work, "library_id": "other"},
                  self.ctx)
        self.assertEqual(caught.exception.code, "E_LIBRARY_MISSING")

    def test_locate_pdf_reports_missing_file_honestly(self):
        (self.portable.library / "Relay Networks in Practice.pdf").unlink()
        payload = _call("litman_locate_pdf", {"doi": "10.1000/relay.2021.7"},
                        self.ctx)
        self.assertFalse(payload["found"])
        self.assertEqual(payload["count"], 1)
        self.assertFalse(payload["matches"][0]["exists"])
        self.assertTrue(payload["matches"][0]["pdf_path"].endswith(".pdf"))

    def test_get_work_returns_files_and_evidence(self):
        payload = _call("litman_get_work", {"doi": "10.1000/relay.2021.7"}, self.ctx)
        self.assertTrue(payload["found"])
        work = payload["work"]
        self.assertEqual(work["work_id"], self.portable.doi_work)
        self.assertEqual(work["external_ids"], {})
        self.assertEqual(len(work["files"]), 1)
        self.assertTrue(work["files"][0]["exists"])
        self.assertEqual(work["files"][0]["tech_state"], "VERIFIED")
        self.assertIn("tech_states", work["evidence"])
        self.assertEqual(_call("litman_get_work", {"doi": "10.9999/nope"},
                               self.ctx)["found"], False)

    def test_get_unresolved_reads_manifest(self):
        path = self.portable.root / "unresolved.json"
        items = [{"doi": "10.1/a", "publisher": "wiley", "title": "A"},
                 {"doi": "10.1/b", "publisher": "wiley", "title": "B"},
                 {"doi": "10.1/c", "publisher": "elsevier", "title": "C"}]
        path.write_text(json.dumps({
            "schema": "lm.unresolved_manifest.v1", "job_id": 4, "library_id": "main",
            "total_items": 9, "unresolved_count": 3, "items": items},
            ensure_ascii=False), encoding="utf-8")
        payload = _call("litman_get_unresolved", {"limit": 2}, self.ctx)
        self.assertTrue(payload["found"])
        self.assertEqual(payload["schema"], "lm.unresolved_manifest.v1")
        self.assertEqual(payload["unresolved_count"], 3)
        self.assertEqual(payload["count"], 2)
        groups = {group["publisher"]: group["count"]
                  for group in payload["publisher_groups"]}
        self.assertEqual(groups, {"wiley": 2, "elsevier": 1})

    def test_get_unresolved_missing_file_is_not_an_error(self):
        payload = _call("litman_get_unresolved", {}, self.ctx)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["found"])
        self.assertEqual(payload["items"], [])

    def test_get_unresolved_corrupt_file_has_a_code(self):
        (self.portable.root / "unresolved.json").write_text("{oops", encoding="utf-8")
        with self.assertRaises(ToolError) as caught:
            _call("litman_get_unresolved", {}, self.ctx)
        self.assertEqual(caught.exception.code, "E_UNRESOLVED_CORRUPT")

    def test_zotero_status_and_scan(self):
        status = _call("litman_zotero_status", {}, self.ctx)
        self.assertTrue(status["ok"])
        self.assertTrue(status["installed"])
        self.assertTrue(status["alignment"]["ok"])
        self.assertEqual(status["library_roots"], [str(self.portable.library)])

        missing = _call("litman_zotero_scan_missing", {"limit": 1}, self.ctx)
        self.assertTrue(missing["ok"])
        self.assertEqual(missing["total"], 2)
        self.assertEqual(missing["returned"], 1)
        self.assertTrue(missing["truncated"])
        self.assertIn(("scan", None), self.zotero.calls)

    # -- 受控写 ----------------------------------------------------------

    def test_import_candidates_writes_metadata_only(self):
        payload = _call("litman_import_candidates", {
            "library_id": "main",
            "items": [{
                "doi": "10.2000/imported.1", "title": "Imported Work",
                "authors": ["Carol Ng"], "first_author_family": "Ng", "year": 2023,
                "journal": "Import Journal", "kind": "ARTICLE", "language": "en",
            }],
        }, self.ctx)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["imported"], 1)
        self.assertFalse(payload["wrote_success"])
        self.assertIsNotNone(payload["job_id"])
        database = Database(self.portable.root)
        try:
            row = database._conn.execute(
                "SELECT state FROM job_items WHERE job_id = ?",
                (payload["job_id"],)).fetchone()
            self.assertIn(row["state"], ("QUEUED", "PENDING"))
            work = database.get_work_by_doi("10.2000/imported.1")
            self.assertIsNotNone(work)
        finally:
            database.close()

    def test_import_candidates_refuses_unknown_library(self):
        with self.assertRaises(ToolError) as caught:
            _call("litman_import_candidates",
                  {"library_id": "nope", "items": [{"doi": "10.1/x"}]}, self.ctx)
        self.assertEqual(caught.exception.code, "E_LIBRARY_MISSING")

    def test_run_oa_download_uses_the_injected_runner(self):
        seen = {}

        def runner(context, params):
            seen.update(params)
            return {"ok": True, "processed": len(params["dois"]),
                    "counts": {"archived_new": 1}, "items": [], "skipped": []}

        payload = _call("litman_run_oa_download",
                        {"library_id": "main", "dois": ["10.1000/relay.2021.7"]},
                        _ctx(self.portable, runner=runner))
        self.assertTrue(payload["ok"])
        self.assertEqual(seen["dois"], ["10.1000/relay.2021.7"])
        self.assertEqual(seen["library_id"], "main")

    def test_run_oa_download_hard_caps_identifiers(self):
        with self.assertRaises(ToolError) as caught:
            _call("litman_run_oa_download",
                  {"library_id": "main",
                   "dois": ["10.1/%d" % index for index in range(51)]}, self.ctx)
        self.assertEqual(caught.exception.code, "E_TOO_MANY_DOIS")

    def test_run_oa_download_refuses_doi_less_work_key(self):
        payload = _call("litman_run_oa_download",
                        {"library_id": "main",
                         "work_keys": ["cstr:32123.14.abc"]}, self.ctx)
        self.assertEqual(payload["processed"], 0)
        self.assertEqual(payload["skipped"][0]["reason"], "E_NEEDS_STAGE3")

    def test_archive_staging_reports_counts_without_claiming_success(self):
        staging = Path(self._tmp.name) / "staging_browser"
        staging.mkdir()
        payload = _call("litman_archive_staging",
                        {"library_id": "main", "staging_dir": str(staging)}, self.ctx)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["scanned"], 0)
        self.assertEqual(payload["archived"], 0)
        self.assertEqual(payload["rejected"], 0)

    def test_archive_staging_rejects_junk_pdf_without_success(self):
        staging = Path(self._tmp.name) / "staging_browser"
        staging.mkdir()
        (staging / "junk.pdf").write_bytes(b"not a pdf at all")
        payload = _call("litman_archive_staging",
                        {"library_id": "main", "staging_dir": str(staging)}, self.ctx)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["archived"], 0)
        self.assertEqual(payload["rejected"], 1)
        self.assertNotEqual(payload["items"][0]["status"], "SUCCESS")

    def test_archive_staging_requires_library(self):
        with self.assertRaises(ToolError) as caught:
            _call("litman_archive_staging", {"library_id": ""}, self.ctx)
        self.assertEqual(caught.exception.code, "E_LIBRARY_REQUIRED")

    def test_zotero_export_delegates_and_keeps_scope(self):
        payload = _call("litman_zotero_export",
                        {"library_id": "main", "work_ids": [self.portable.doi_work],
                         "format": "ris", "incremental_only": False}, self.ctx)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["exported"], 1)
        self.assertEqual(payload["format"], "ris")
        self.assertIn(("export", "main", "ris", False), self.zotero.calls)

    def test_zotero_push_caps_and_matches(self):
        payload = _call("litman_zotero_push",
                        {"library_id": "main",
                         "work_ids": [self.portable.doi_work, self.portable.cstr_work]},
                        self.ctx)
        self.assertEqual(payload["pushed"], 2)
        self.assertEqual(payload["matched"], 2)
        with self.assertRaises(ToolError) as caught:
            _call("litman_zotero_push",
                  {"library_id": "main", "work_ids": list(range(1, 52))}, self.ctx)
        self.assertEqual(caught.exception.code, "E_TOO_MANY_WORKS")
        with self.assertRaises(ToolError) as caught:
            _call("litman_zotero_push", {"library_id": "main", "work_ids": []},
                  self.ctx)
        self.assertEqual(caught.exception.code, "E_PARAMS")


# --------------------------------------------------------------------------- #
# 4. 跨进程只读并发：桌面端持锁扫描时，MCP 仍必须能读
# --------------------------------------------------------------------------- #


class CrossProcessReadOnly(unittest.TestCase):
    """MCP 是独立子进程，``db_access`` 的进程内 busy 标志在它这里永远是空的。

    这里用一个**未关闭**的 ``Database`` 模拟"另一个进程正持有 .litman.lock"
    （同进程第二次获取会走同一个互斥路径，报的也是 ``E_DB_LOCKED``）：只读工具
    必须照常返回结果，写工具必须继续被锁挡在门外。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.portable = _Portable(Path(self._tmp.name))
        self.holder = Database(self.portable.root)
        self.addCleanup(self.holder.close)
        self.ctx = _ctx(self.portable)

    def test_read_only_tools_survive_a_held_lock(self):
        libraries = _call("litman_list_libraries", {}, self.ctx)
        self.assertTrue(libraries["ok"])
        self.assertEqual(libraries["libraries"][0]["work_count"], 3)

        found = _call("litman_search_works", {"query": "relay"}, self.ctx)
        self.assertTrue(found["ok"])
        self.assertTrue(any(item["doi"] == "10.1000/relay.2021.7"
                            for item in found["items"]))

        located = _call("litman_locate_pdf", {"doi": "10.1000/relay.2021.7"},
                        self.ctx)
        self.assertTrue(located["found"])
        self.assertTrue(Path(located["matches"][0]["pdf_path"]).is_file())

        work = _call("litman_get_work", {"work_id": self.portable.cstr_work},
                     self.ctx)
        self.assertTrue(work["found"])
        self.assertEqual(work["work"]["title"], "中继网络可靠传输研究")

    def test_write_tools_still_refuse_with_db_busy(self):
        with self.assertRaises(ToolError) as caught:
            _call("litman_import_candidates", {
                "library_id": "main",
                "items": [{"doi": "10.2000/blocked.1", "title": "Blocked"}],
            }, self.ctx)
        self.assertEqual(caught.exception.code, "E_DB_BUSY")


# --------------------------------------------------------------------------- #
# 5. HTTP 端点与诊断
# --------------------------------------------------------------------------- #


class HttpSurface(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        web = base / "web"
        web.mkdir()
        (web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")

        from litman.server.app import start_server

        self.handle = await start_server(self.root, web)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()

    async def call(self, path: str):
        async with self.session.get(self.base + path,
                                    headers={"X-Litman-Token": self.token}) as response:
            return response.status, await response.json()

    async def test_mcp_config_endpoint(self):
        status, body = await self.call("/api/mcp/config")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["server_name"], "litman")
        self.assertEqual(body["tool_count"], 17)
        self.assertEqual(len(body["tools"]), 17)
        self.assertIn("2025-03-26", body["protocol_versions"])
        self.assertFalse(body["config_exists"])
        parsed = json.loads(body["config_json"])
        self.assertIn("litman", parsed["mcpServers"])
        self.assertIn("mcp", parsed["mcpServers"]["litman"]["args"])

    async def test_diagnostics_carries_lightweight_mcp_status(self):
        status, body = await self.call("/api/diagnostics")
        self.assertEqual(status, 200, body)
        summary = body["mcp"]
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["tool_count"], 17)
        self.assertFalse(summary["config_exists"])

    async def test_mcp_config_reports_corruption_without_rewriting(self):
        path = self.root / ".mcp.json"
        path.write_text("{bad", encoding="utf-8")
        status, body = await self.call("/api/mcp/config")
        self.assertEqual(status, 200, body)
        self.assertFalse(body["config_ok"])
        self.assertEqual(body["config_error"], "E_MCP_CONFIG_CORRUPT")
        self.assertIn("litman", json.loads(body["config_json"])["mcpServers"])
        self.assertEqual(path.read_text(encoding="utf-8"), "{bad")


# --------------------------------------------------------------------------- #
# 6. CLI / 同步脚本 / 技能 / 前端 / 隐私
# --------------------------------------------------------------------------- #


class Wiring(unittest.TestCase):
    def test_cli_has_mcp_subcommand(self):
        from litman.cli import build_parser

        args = build_parser().parse_args(["mcp", "--portable-root", str(REPO)])
        self.assertEqual(args.command, "mcp")
        self.assertEqual(args.func.__name__, "cmd_mcp")
        self.assertEqual(args.portable_root, str(REPO))

    def test_cli_mcp_writes_nothing_to_stdout_on_startup_error(self):
        """参数错误时只能写 stderr：stdout 是协议通道。"""
        source = CLI.read_text(encoding="utf-8")
        self.assertIn("def cmd_mcp", source)
        self.assertIn('file=sys.stderr', source[source.index("def cmd_mcp"):
                                                   source.index("def _pipeline_paths")])

    def test_terminal_manager_syncs_mcp_config(self):
        source = PTY.read_text(encoding="utf-8")
        self.assertIn("sync_mcp_config(self.portable_root)", source)
        self.assertIn("self.mcp_sync_status", source)

    def test_app_exposes_readonly_endpoint(self):
        source = APP.read_text(encoding="utf-8")
        self.assertIn('r.add_get("/api/mcp/config", _mcp_config)', source)
        self.assertIn('"mcp": _mcp_summary', source)

    def test_sync_script_protects_mcp_json_and_keeps_bom(self):
        raw = SYNC_PS1.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "sync_portable_dist.ps1 丢了 UTF-8 BOM")
        text = raw.decode("utf-8-sig")
        self.assertIn("$ProtectedFiles", text)
        protected = text[text.index("$ProtectedFiles"):text.index("$ExeName")]
        self.assertIn("'.mcp.json'", protected)

    def test_skills_teach_mcp_first_and_keep_cli_fallback(self):
        for path in (SKILL_DISCOVERY, SKILL_CAMPUS):
            text = path.read_text(encoding="utf-8")
            self.assertIn("MCP", text, path.name)
            self.assertIn("LITMAN_CLI", text, path.name)
            self.assertIn("litman_locate_pdf", text, path.name)
        discovery = SKILL_DISCOVERY.read_text(encoding="utf-8")
        for name in ("litman_search_works", "litman_import_candidates",
                     "litman_run_oa_download", "litman_archive_staging",
                     "litman_zotero_export", "litman_zotero_push"):
            self.assertIn(name, discovery)
        campus = SKILL_CAMPUS.read_text(encoding="utf-8")
        for name in ("litman_get_unresolved", "litman_archive_staging",
                     "litman_run_oa_download"):
            self.assertIn(name, campus)

    def test_frontend_contract(self):
        api = UI_API.read_text(encoding="utf-8")
        self.assertIn("mcpConfig", api)
        self.assertIn('"/api/mcp/config"', api)
        types = read_types(UI_TYPES)
        self.assertIn("interface McpConfigPayload", types)
        self.assertIn("interface McpToolSummary", types)
        settings = UI_SETTINGS.read_text(encoding="utf-8")
        self.assertIn("<McpCard", settings)
        grid_end = _grid_close_index(settings)
        self.assertGreater(settings.index("<McpCard"), grid_end,
                           "MCP 卡片必须在 settings-grid 之外（否则破坏 Wave 8 网格）")
        self.assertGreater(settings.index("<McpCard"),
                           settings.index("<AgentsCard"),
                           "MCP 卡片必须排在 AgentsCard 之后")
        card = UI_CARD.read_text(encoding="utf-8")
        self.assertIn("config_json", card)
        self.assertIn("navigator.clipboard", card)
        self.assertIn("McpConfigPayload", card)
        help_page = UI_HELP.read_text(encoding="utf-8")
        self.assertIn('id="mcp-integration"', help_page)

    def test_english_dictionary_covers_every_new_string(self):
        en = UI_EN.read_text(encoding="utf-8")
        card = UI_CARD.read_text(encoding="utf-8")
        help_page = UI_HELP.read_text(encoding="utf-8")
        needed = [
            "MCP 服务集成", "个工具", "重新读取配置", "查看 MCP 接入说明",
            "MCP 配置已复制到剪贴板", "复制失败：{reason}",
            ".mcp.json 已就绪，终端启动时自动合并",
            ".mcp.json 无法解析，已保留原文件不覆盖",
            ".mcp.json 尚未生成：打开任意 Agent 终端即自动创建",
            "查看标准配置 JSON", "一键复制 MCP 配置（供 Claude / CodeBuddy / Cursor / Antigravity）",
            "已复制", "内置 MCP 服务（stdio）", "接入方式有三种，任选其一即可：",
        ]
        for key in needed:
            self.assertIn('"%s"' % key, en, "en.ts 缺少词条：%s" % key)
        self.assertIn("tools", card)
        self.assertIn("mcp-integration", help_page)

    def test_no_developer_paths_leak_into_wave21_files(self):
        # sync_portable_dist.ps1 里本来就有一个通用示例盘符（帮助文本），不在此列；
        # 它的编码与保护清单由上面的用例单独盯住。
        targets = list(MCP_DIR.glob("*.py")) + [
            CLI, PTY, APP, SKILL_DISCOVERY, SKILL_CAMPUS,
            UI_API, UI_TYPES, UI_EN, UI_SETTINGS, UI_HELP, UI_CARD,
            Path(__file__),
        ]
        for path in targets:
            text = path.read_text(encoding="utf-8", errors="replace")
            for pattern in LEAK_PATTERNS:
                self.assertNotIn(pattern, text, "%s 泄露了本机路径" % path.name)


if __name__ == "__main__":
    unittest.main()
