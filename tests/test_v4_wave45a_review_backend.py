"""V4.3.1 Wave 45A 验收：数据库索引治理、事件循环解阻、公共核收口与死代码清理。

全部离线：临时便携根、127.0.0.1 上的 aiohttp 测试客户端、纯内存假 transport。
断言只钉不变量，不写死任何开发机路径或真实密钥。
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
SRC = SOURCE / "src"
for _entry in (str(SOURCE), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman import env_lookup  # noqa: E402
from litman.acquisition import (  # noqa: E402
    downloader,
    shadow_annas,
    shadow_common,
    shadow_libgen,
    shadow_scihub,
    source_registry,
    source_sdk,
)
from litman.acquisition.builtin_sources import (  # noqa: E402
    bhl,
    core_oa,
    elsevier_tdm,
    openalex,
    openalex_content,
    semantic_scholar,
    unpaywall,
    wiley_tdm,
)
from litman.acquisition.sources import LastResortShadowAdapter  # noqa: E402
from litman.db import Database, DatabaseError  # noqa: E402
from litman.db import database as db_module  # noqa: E402
from litman.mcp import tools as mcp_tools  # noqa: E402
from litman.pipeline.discovery_store import DiscoverySessionStore  # noqa: E402
from litman.portable import (  # noqa: E402
    SHADOW_FALLBACK_RISK_NOTICE,
    PortableConfig,
    init_portable_root,
    save_config,
)
from litman.server import app as app_module  # noqa: E402
from litman.server import http_utils  # noqa: E402
from litman.server import pipeline_manager as pm_module  # noqa: E402
from litman.server.app import create_app  # noqa: E402
from litman.server.auth import AccessGuard  # noqa: E402

TOKEN_HEADER = "X-Litman-Token"

NEW_INDEXES = ("idx_source_attempts_job_item", "idx_identity_evidence_work",
               "idx_jobs_library_state")
REDUNDANT_INDEXES = ("idx_files_lib_rel", "idx_work_files_library")

_ABSENT_ENV = "LITMAN_W45A_DEFINITELY_ABSENT_SECRET"


def _index_names(conn) -> set:
    return {str(row[0]) for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}


class _TempRoot(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"


# --------------------------------------------------------------------------- #
# 1. 数据库：SCHEMA v5 / 索引治理 / synchronous=NORMAL
# --------------------------------------------------------------------------- #
class DatabaseIndexGovernanceTests(_TempRoot):
    def test_new_store_is_v5_with_governed_indexes_and_normal_synchronous(self):
        db = Database(self.root)
        try:
            self.assertEqual(db_module.SCHEMA_VERSION, 5)
            self.assertEqual(db._user_version(), 5)
            mode = str(db._conn.execute("PRAGMA journal_mode").fetchone()[0])
            sync = int(db._conn.execute("PRAGMA synchronous").fetchone()[0])
            names = _index_names(db._conn)
        finally:
            db.close()
        self.assertEqual(mode.casefold(), "wal")
        self.assertEqual(sync, 1, "WAL 下 synchronous 必须是 NORMAL(1) 而非 FULL(2)")
        for name in NEW_INDEXES:
            self.assertIn(name, names)
        for name in REDUNDANT_INDEXES:
            self.assertNotIn(name, names)

    def test_v4_store_reopens_as_v5_and_governs_indexes(self):
        Database(self.root).close()
        db_path = self.root / "data" / db_module.DB_FILENAME
        conn = sqlite3.connect(str(db_path))
        try:
            for name in NEW_INDEXES:
                conn.execute("DROP INDEX IF EXISTS %s" % name)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_files_lib_rel"
                         " ON files(library_id, rel_path)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_work_files_library"
                         " ON work_files(library_id)")
            conn.execute("PRAGMA user_version = 4")
            conn.commit()
        finally:
            conn.close()

        db = Database(self.root)
        try:
            self.assertEqual(db._user_version(), 5)
            names = _index_names(db._conn)
        finally:
            db.close()
        for name in NEW_INDEXES:
            self.assertIn(name, names)
        for name in REDUNDANT_INDEXES:
            self.assertNotIn(name, names)
        backups = list((self.root / "backups").glob("pre-v5-*.sqlite3"))
        self.assertEqual(len(backups), 1, "v4→v5 迁移前必须留一份 pre-v5 备份")

    def test_schema_v1_sql_matches_index_governance(self):
        text = (SRC / "litman" / "db" / "schema_v1.sql").read_text(encoding="utf-8")
        for name in NEW_INDEXES:
            self.assertIn(name, text)
        self.assertNotIn("CREATE INDEX IF NOT EXISTS idx_files_lib_rel", text)
        self.assertNotIn("CREATE INDEX IF NOT EXISTS idx_work_files_library", text)
        governance = "\n".join(db_module.INDEX_GOVERNANCE_SQL)
        for name in NEW_INDEXES:
            self.assertIn(name, governance)

    def test_discovery_store_has_no_duplicate_index_and_drops_legacy(self):
        store = DiscoverySessionStore(self.root)
        with store._connect():
            pass
        conn = sqlite3.connect(str(store.path))
        try:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_discovery_files_session"
                         " ON discovery_files(session_id, file_index)")
            conn.commit()
        finally:
            conn.close()
        with store._connect() as conn:
            names = _index_names(conn)
        self.assertNotIn("idx_discovery_files_session", names)
        self.assertIn("ux_discovery_files_session_file", names)


# --------------------------------------------------------------------------- #
# 2. 事件循环解阻：_health / _libraries 真实请求 + 工作线程验证
# --------------------------------------------------------------------------- #
class EventLoopUnblockTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.root.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>",
                                             encoding="utf-8")
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        db = Database(self.root)
        db.register_library("main", "Main", str(self.root / "library"))
        db.close()
        self.guard = AccessGuard()
        app = create_app(
            self.root, self.web,
            guard=self.guard,
            grobid_probe=lambda: {"available": False, "base": "http://127.0.0.1:8070"},
            which_fn=lambda name: None,
            folder_picker=lambda _start: None,
        )
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.guard.bind(self.client.server.port)

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmp.cleanup()

    def _headers(self) -> dict:
        return {TOKEN_HEADER: self.guard.token}

    async def test_health_probe_runs_off_the_event_loop_thread(self):
        loop_thread = threading.get_ident()
        seen: list = []
        real = app_module._health_probe

        def wrapped(root, themes):
            seen.append(threading.get_ident())
            return real(root, themes)

        with mock.patch.object(app_module, "_health_probe", wrapped):
            response = await self.client.get("/api/health", headers=self._headers())
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["ok"])
        self.assertIn("db_locked", body)
        self.assertTrue(str(body["active_theme"]))
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(seen[0], loop_thread,
                            "健康探测必须通过 asyncio.to_thread 跑在工作线程")

    async def test_libraries_read_runs_off_the_event_loop_thread(self):
        loop_thread = threading.get_ident()
        seen: list = []
        real = pm_module._read_libraries

        def wrapped(root):
            seen.append(threading.get_ident())
            return real(root)

        with mock.patch.object(pm_module, "_read_libraries", wrapped):
            response = await self.client.get("/api/libraries", headers=self._headers())
            body = await response.json()
        self.assertEqual(response.status, 200, body)
        self.assertTrue(body["ok"])
        self.assertIsInstance(body["libraries"], list)
        self.assertEqual([row["id"] for row in body["libraries"]], ["main"])
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(seen[0], loop_thread,
                            "库列表 SQLite 读必须通过 asyncio.to_thread 跑在工作线程")


# --------------------------------------------------------------------------- #
# 3. server 公共 HTTP 工具统一收口
# --------------------------------------------------------------------------- #
class HttpUtilsTests(unittest.TestCase):
    def test_helpers_behave_consistently(self):
        self.assertTrue(http_utils.truthy(True))
        self.assertTrue(http_utils.truthy(" YES "))
        self.assertFalse(http_utils.truthy(False))
        self.assertFalse(http_utils.truthy(None))
        self.assertFalse(http_utils.truthy("maybe"))

        locked = DatabaseError("E_DB_LOCKED", "busy")
        other = DatabaseError("E_DB_CORRUPT", "bad")
        self.assertEqual(http_utils.db_status(locked), 409)
        self.assertEqual(http_utils.db_status(other), 503)
        locked_resp = http_utils.db_failure(locked)
        payload = json.loads(locked_resp.text)
        self.assertEqual(locked_resp.status, 409)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "E_DB_LOCKED")
        self.assertTrue(payload["busy"])
        other_resp = http_utils.db_failure(other)
        self.assertEqual(other_resp.status, 503)
        self.assertFalse(json.loads(other_resp.text)["busy"])

        plain = http_utils.json_response({"ok": True})
        self.assertEqual(plain.headers.get("Cache-Control"), "no-store")
        self.assertEqual(http_utils.json_response({"ok": True}, 201, cache=True).status, 201)

        z = http_utils.utc_now_z()
        self.assertTrue(z.endswith("Z"))
        self.assertIsNotNone(datetime.fromisoformat(z.replace("Z", "+00:00")))
        ms = http_utils.utc_now_ms()
        self.assertIn(".", ms)
        self.assertIsNotNone(datetime.fromisoformat(ms))

    def test_http_utils_exports_are_the_single_implementation(self):
        expected = {
            "json_response": "http_utils",
            "read_json": "http_utils",
            "truthy": "http_utils",
            "db_status": "http_utils",
            "db_failure": "http_utils",
            "library_roots": "http_utils",
            "utc_now_z": "http_utils",
            "utc_now_ms": "http_utils",
        }
        for func_name in expected:
            func = getattr(http_utils, func_name)
            self.assertEqual(func.__module__, "litman.server.http_utils", func_name)

        identities = (
            ("app", "_json", http_utils.json_response),
            ("app", "_read_json", http_utils.read_json),
            ("app", "_library_roots", http_utils.library_roots),
            ("library_shared", "_json", http_utils.json_response),
            ("library_shared", "_read_json", http_utils.read_json),
            ("library_shared", "_db_status", http_utils.db_status),
            ("library_shared", "_db_failure", http_utils.db_failure),
            ("pipeline_manager", "_json", http_utils.json_response),
            ("pipeline_manager", "_truthy", http_utils.truthy),
            ("review_sources_api", "_json", http_utils.json_response),
            ("review_sources_api", "_read_json", http_utils.read_json),
            ("review_sources_api", "_db_status", http_utils.db_status),
            ("review_sources_api", "_db_failure", http_utils.db_failure),
            ("review_sources_api", "_truthy", http_utils.truthy),
            ("stage3_bridge", "_json", http_utils.json_response),
            ("stage3_bridge", "_truthy", http_utils.truthy),
            ("zotero_api", "_json", http_utils.json_response),
            ("zotero_api", "_read_json", http_utils.read_json),
            ("zotero_api", "_library_roots", http_utils.library_roots),
            ("library_browse_api", "_json", http_utils.json_response),
            ("library_browse_api", "_truthy", http_utils.truthy),
            ("library_adopt_api", "_json", http_utils.json_response),
            ("library_adopt_api", "_utc_now", http_utils.utc_now_ms),
            ("task_runner", "_json", http_utils.json_response),
            ("task_runner", "_utc_now", http_utils.utc_now_z),
        )
        for module_name, attr, expected_func in identities:
            module = importlib.import_module("litman.server." + module_name)
            self.assertIs(getattr(module, attr), expected_func,
                          "%s.%s 没有复用 http_utils" % (module_name, attr))

    def test_server_modules_do_not_redefine_shared_helpers(self):
        modules = ("app.py", "library_shared.py", "pipeline_manager.py",
                   "review_sources_api.py", "stage3_bridge.py", "zotero_api.py",
                   "library_browse_api.py", "library_adopt_api.py", "task_runner.py")
        banned = ("def _json(", "def _truthy(", "def _db_status(", "def _db_failure(",
                  "def _library_roots(", "def _utc_now(")
        for filename in modules:
            text = (SRC / "litman" / "server" / filename).read_text(encoding="utf-8")
            self.assertIn("from .http_utils import", text, filename)
            for token in banned:
                self.assertNotIn(token, text, "%s 仍定义重复辅助 %s" % (filename, token))
            if filename not in ("pipeline_manager.py", "stage3_bridge.py"):
                self.assertNotIn("def _read_json(", text, filename)

    def test_library_roots_reads_registered_root(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "portable"
        db = Database(root)
        library_dir = root / "library"
        db.register_library("main", "Main", str(library_dir))
        db.close()
        self.assertEqual(http_utils.library_roots(root), [str(library_dir)])


class HttpUtilsRequestTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        app = web.Application()

        async def echo(request):
            return http_utils.json_response({"echo": await http_utils.read_json(request)})

        app.router.add_post("/echo", echo)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()

    async def test_validation_and_error_shapes(self):
        ok = await self.client.post("/echo", json={"a": 1})
        self.assertEqual(ok.status, 200)
        self.assertEqual(await ok.json(), {"echo": {"a": 1}})
        empty = await self.client.post("/echo", data=b"",
                                       headers={"Content-Type": "application/json"})
        self.assertEqual(empty.status, 200)
        self.assertEqual(await empty.json(), {"echo": {}})
        bad = await self.client.post("/echo", data=b"{not json",
                                       headers={"Content-Type": "application/json"})
        self.assertEqual(bad.status, 400)
        self.assertEqual((await bad.json())["error"], "E_BAD_JSON")
        wrong = await self.client.post("/echo", json=[1, 2])
        self.assertEqual(wrong.status, 400)
        self.assertEqual((await wrong.json())["error"], "E_BAD_JSON")


# --------------------------------------------------------------------------- #
# 4. L2 影子库公共核与安全红线
# --------------------------------------------------------------------------- #
class ShadowCommonTests(unittest.TestCase):
    def test_three_kernels_alias_common_primitives(self):
        self.assertIs(shadow_scihub._normalize_mirror, shadow_common.normalize_mirror)
        self.assertIs(shadow_scihub._absolutize, shadow_common.absolutize)
        self.assertIs(shadow_libgen._absolutize, shadow_common.absolutize_strict)
        self.assertIs(shadow_annas._absolutize, shadow_common.absolutize_strict)
        for module in (shadow_scihub, shadow_libgen, shadow_annas):
            text = Path(module.__file__).read_text(encoding="utf-8")
            self.assertIn("shadow_common", text)
            self.assertIn("def mirrors_from_env", text)
            self.assertIn("def _fetch_page", text)

    def test_mirror_parsing_preserves_each_kernel_contract(self):
        self.assertEqual(
            shadow_scihub.mirrors_from_env(
                {"SCIHUB_MIRRORS": "HTTPS://A.example/;https://a.example,ftp://x"}),
            ["https://A.example", "https://a.example"])
        self.assertEqual(
            shadow_libgen.mirrors_from_env(
                {"LITMAN_LIBGEN_MIRRORS": "https://m1.example/, https://m2.example"}),
            ["https://m1.example", "https://m2.example"])
        self.assertTrue(shadow_libgen.mirrors_from_env({"LITMAN_LIBGEN_MIRRORS": "ftp://bad"}))
        self.assertEqual(
            shadow_annas.mirrors_from_env(
                {"LITMAN_ANNAS_MIRRORS": "https://x.example/,https://x.example"}),
            ["https://x.example"])
        self.assertEqual(shadow_scihub.mirrors_from_env({}), list(shadow_scihub.DEFAULT_MIRRORS))
        self.assertEqual(shadow_scihub.mirrors_from_env(
            {"SCIHUB_MIRRORS": "https://user:pass@evil.example"}), list(shadow_scihub.DEFAULT_MIRRORS))

    def test_absolutize_semantics_are_not_weakened_by_dedup(self):
        self.assertEqual(shadow_common.absolutize("/a.pdf", "https://x/"),
                         "https://x/a.pdf")
        self.assertEqual(shadow_common.absolutize("//cdn/x.pdf", "https://x"), "https://cdn/x.pdf")
        self.assertEqual(shadow_common.absolutize_strict("javascript:alert(1)", "https://x"), "")
        self.assertEqual(shadow_common.absolutize_strict("/a.pdf", "https://x"), "https://x/a.pdf")
        self.assertEqual(shadow_common.absolutize_strict("https://y/a.pdf", "https://x"),
                         "https://y/a.pdf")

    def test_fetch_page_keeps_retry_after_only_for_scihub_and_never_adds_headers(self):
        class _Transport:
            def __init__(self, result):
                self.result = result
                self.calls = []

            def fetch_bytes(self, url, headers=None, max_bytes=None):
                self.calls.append((url, dict(headers or {}), max_bytes))
                return self.result

        t = _Transport((200, {"Content-Type": "text/html"}, b"<html>ok</html>"))
        status, headers, body = shadow_scihub._fetch_page(t, "https://x/10.1/a")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"<html>ok</html>")
        _url, sent_headers, _max_bytes = t.calls[0]
        self.assertEqual(set(sent_headers), {"User-Agent", "Accept"})
        self.assertTrue(headers)

        class _Raises2:
            def fetch_bytes(self, url, headers=None, max_bytes=None):
                raise urllib.error.HTTPError(url, 429, "rate",
                                             {"Retry-After": "3"}, None)

        with self.assertRaises(shadow_scihub.SciHubRequestError) as caught:
            shadow_scihub._fetch_page(_Raises2(), "https://x/10.1/a")
        self.assertEqual(caught.exception.retry_after, 3.0)
        with self.assertRaises(shadow_scihub.SciHubRequestError) as caught2:
            shadow_libgen._fetch_page(_Raises2(), "https://x/10.1/a")
        self.assertIsNone(caught2.exception.retry_after)

    def test_l1_l2_double_gate_notice_tls_and_mcp_redlines_unchanged(self):
        class _Forbidden:
            calls = 0

            def fetch_bytes(self, *args, **kwargs):
                self.calls += 1
                raise AssertionError("L2 门控未关：不允许发请求")

        transport = _Forbidden()
        disabled = LastResortShadowAdapter(enabled=False, transport=transport)
        result = disabled.fetch(doi="10.1/x", l1_exhausted=True)
        self.assertEqual(result.code, "SKIPPED_DISABLED")
        self.assertTrue(result.skipped)
        self.assertEqual(transport.calls, 0)

        enabled = LastResortShadowAdapter(enabled=True, transport=transport)
        result = enabled.fetch(doi="10.1/x")
        self.assertEqual(result.code, "NO_CANDIDATE")
        self.assertTrue(result.skipped)
        self.assertEqual(transport.calls, 0)

        self.assertIn("法律风险", SHADOW_FALLBACK_RISK_NOTICE)
        self.assertIn("安全风险", SHADOW_FALLBACK_RISK_NOTICE)
        self.assertIn(shadow_scihub.ErrorKind.TLS_CERT, shadow_scihub.HARD_FAULT_KINDS)
        for module in (shadow_common, shadow_scihub, shadow_libgen, shadow_annas):
            text = Path(module.__file__).read_text(encoding="utf-8")
            for banned in ("CERT_NONE", "_create_unverified_context", "check_hostname",
                           "solve_captcha", "2captcha", "anticaptcha"):
                self.assertNotIn(banned, text, "%s: %s" % (module.__name__, banned))

        config = PortableConfig(enable_shadow_library_fallback=True,
                                enabled_custom_sources=["scihub", "custom-ok"])
        clone = mcp_tools._l1_only_config(config)
        self.assertFalse(clone.enable_shadow_library_fallback)
        self.assertNotIn("scihub", clone.enabled_custom_sources)
        self.assertTrue(config.enable_shadow_library_fallback, "不得改写调用方原配置")
        names = [tool.name.casefold() for tool in mcp_tools.TOOLS]
        for hint in mcp_tools.FORBIDDEN_TOOL_HINTS:
            for name in names:
                self.assertNotIn(hint, name, "MCP 不得暴露 %s" % name)


# --------------------------------------------------------------------------- #
# 5. env_lookup 全源热读取与测试隔离
# --------------------------------------------------------------------------- #
class EnvLookupAllSourceTests(unittest.TestCase):
    def test_first_env_precedence_strip_and_injected_environ_isolation(self):
        with mock.patch.dict(os.environ, {"LITMAN_W45A_FIRST": "  host  ",
                                          "LITMAN_W45A_SECOND": " second "}):
            self.assertEqual(env_lookup.first_env(("LITMAN_W45A_FIRST", "LITMAN_W45A_SECOND")),
                             "host")
            self.assertEqual(env_lookup.first_env(
                ("LITMAN_W45A_FIRST", "LITMAN_W45A_SECOND"),
                {"LITMAN_W45A_SECOND": "  injected  "}), "injected")
            self.assertEqual(env_lookup.first_env(("LITMAN_W45A_FIRST",), {}), "")
        with mock.patch.dict(os.environ, {"LITMAN_W45A_EMPTY": ""}):
            self.assertEqual(env_lookup.first_env(("LITMAN_W45A_EMPTY",)), "")

    def test_patch_dict_never_falls_back_to_host_registry(self):
        with mock.patch.dict(os.environ, {"UNPAYWALL_EMAIL": ""}):
            with mock.patch.object(env_lookup, "_from_registry",
                                   return_value="LEAK-FROM-REGISTRY") as registry:
                self.assertEqual(env_lookup.first_env(("UNPAYWALL_EMAIL",)), "")
                self.assertEqual(unpaywall.unpaywall_email_from_env(), "")
                adapter = unpaywall.UnpaywallSourceAdapter(object())
                self.assertEqual(adapter.email, "")
                self.assertFalse(adapter.enabled)
                self.assertEqual(env_lookup.first_env((_ABSENT_ENV,)), "")
                registry.assert_not_called()

    def test_registry_fallback_only_when_explicitly_requested(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(_ABSENT_ENV, None)
            with mock.patch.object(env_lookup.sys, "platform", "win32"):
                with mock.patch.object(env_lookup, "_from_registry",
                                       return_value="live-value") as registry:
                    self.assertEqual(env_lookup.first_env((_ABSENT_ENV,)), "")
                    registry.assert_not_called()
                    self.assertEqual(
                        env_lookup.first_env((_ABSENT_ENV,), registry=True), "live-value")
                    registry.assert_called_once_with(_ABSENT_ENV)

    def test_all_sources_read_environment_hot_through_env_lookup(self):
        cases = (
            (bhl, bhl.BhlOAAdapter, bhl.BHL_KEY_ENV, "api_key"),
            (core_oa, core_oa.CoreOAAdapter, core_oa.CORE_KEY_ENV, "api_key"),
            (openalex, openalex.OpenAlexSourceAdapter, openalex.OPENALEX_KEY_ENV, "api_key"),
            (openalex_content, openalex_content.OpenAlexContentAdapter,
             openalex_content.OPENALEX_KEY_ENV, "api_key"),
            (semantic_scholar, semantic_scholar.SemanticScholarOAAdapter,
             semantic_scholar.S2_KEY_ENV, "api_key"),
            (unpaywall, unpaywall.UnpaywallSourceAdapter, unpaywall.UNPAYWALL_EMAIL_ENV[0],
             "email"),
        )
        for module, cls, env_name, attr in cases:
            with self.subTest(module=module.__name__):
                with mock.patch.dict(os.environ, {env_name: "  hot-1  "}):
                    self.assertEqual(getattr(cls(object()), attr), "hot-1")
                with mock.patch.dict(os.environ, {env_name: "  hot-2  "}):
                    self.assertEqual(getattr(cls(object()), attr), "hot-2")
                with mock.patch.dict(os.environ, {env_name: ""}):
                    self.assertEqual(getattr(cls(object()), attr), "")

        with mock.patch.dict(os.environ, {"ELSEVIER_API_KEY": " elsevier-key ",
                                          "ELSEVIER_PDF_OPT_IN": " YES "}):
            self.assertEqual(elsevier_tdm.api_key(), "elsevier-key")
            self.assertTrue(elsevier_tdm.pdf_opt_in())
        with mock.patch.dict(os.environ, {"WILEY_TDM_TOKEN": " wiley-token "}):
            self.assertEqual(wiley_tdm.tdm_token(), "wiley-token")
        self.assertEqual(elsevier_tdm.api_key({"ELSEVIER_KEY": " injected "}), "injected")
        self.assertEqual(wiley_tdm.tdm_token({"TDM_API_TOKEN": " injected "}), "injected")

        with mock.patch.dict(os.environ, {"WILEY_TDM_TOKEN": " wiley-token "}):
            downloader_stub = object.__new__(downloader.StreamDownloader)
            downloader_stub._openalex_content_hosts = downloader.OPENALEX_CONTENT_HOSTS
            downloader_stub._wiley_tdm_hosts = ("api.wiley.com",)
            downloader_stub._elsevier_tdm_hosts = ("api.elsevier.com",)
            headers = downloader_stub._host_auth_headers(
                "https://api.wiley.com/onlinelibrary/tdm/v1/articles/10.1/x")
            self.assertEqual(headers, {"Wiley-TDM-Client-Token": "wiley-token"})

        with mock.patch.dict(os.environ, {"LITMAN_W45A_REQUIRED": "x"}):
            self.assertEqual(source_registry._missing_env(["LITMAN_W45A_REQUIRED"]), [])
        with mock.patch.dict(os.environ, {"LITMAN_W45A_REQUIRED": ""}):
            self.assertEqual(source_registry._missing_env(["LITMAN_W45A_REQUIRED"]),
                             ["LITMAN_W45A_REQUIRED"])
        with mock.patch.dict(os.environ, {"ALLOWED_W45A": "  sdk-value  "}):
            ctx = source_sdk.SourceContext(object(), allowed_env=("ALLOWED_W45A",))
            self.assertEqual(ctx.env("ALLOWED_W45A"), "sdk-value")
            self.assertEqual(ctx.env("NOT_ALLOWED"), "")

    def test_acquisition_files_have_no_direct_environ_reads(self):
        relative = (
            "acquisition/builtin_sources/bhl.py",
            "acquisition/builtin_sources/core_oa.py",
            "acquisition/builtin_sources/openalex.py",
            "acquisition/builtin_sources/openalex_content.py",
            "acquisition/builtin_sources/semantic_scholar.py",
            "acquisition/builtin_sources/unpaywall.py",
            "acquisition/builtin_sources/elsevier_tdm.py",
            "acquisition/builtin_sources/wiley_tdm.py",
            "acquisition/downloader.py",
            "acquisition/source_registry.py",
            "acquisition/source_sdk.py",
        )
        for rel in relative:
            text = (SRC / "litman" / rel).read_text(encoding="utf-8")
            self.assertNotIn("os.environ", text, rel)
            self.assertNotIn("os.getenv", text, rel)
            self.assertNotIn("_first_env", text, rel)
        shadow_text = (SRC / "litman" / "acquisition" / "shadow_common.py").read_text(
            encoding="utf-8")
        self.assertNotIn("os.environ.get", shadow_text)
        self.assertNotIn("os.getenv", shadow_text)


# --------------------------------------------------------------------------- #
# 6. 死代码清理
# --------------------------------------------------------------------------- #
class DeadCodeRemovalTests(unittest.TestCase):
    def test_dead_modules_tests_and_tools_are_gone(self):
        removed = (
            "src/literature_manager",
            "tests/test_baseline_capability_gate.py",
            "tests/test_core_sec001_slice01.py",
            "tests/test_core_sec001_slice02.py",
            "tests/test_core_sec001_slice03.py",
            "tests/test_core_sec001_slice03_security.py",
            "tests/test_core_slice04_evidence.py",
            "tests/test_core_slice04_crosscheck.py",
            "tools/verify_slice04_evidence.py",
            "src/litman/acquisition/oa_transport.py",
            "src/litman/acquisition/oa_fixture_provider.py",
            "src/litman/discovery/doi_clipboard.py",
        )
        for rel in removed:
            self.assertFalse((SOURCE / rel).exists(), rel)
        self.assertTrue((SOURCE / "tests" / "test_v2_t0_sync_and_docs.py").is_file())

    def test_consolidation_test_no_longer_imports_oa_transport(self):
        text = (SOURCE / "tests" / "test_m1a_core_consolidation.py").read_text(
            encoding="utf-8")
        self.assertNotIn("oa_transport", text)
        self.assertNotIn("DispatchSingleUse", text)


# --------------------------------------------------------------------------- #
# 7. 纯标准库并行测试工具
# --------------------------------------------------------------------------- #
class ParallelToolTests(unittest.TestCase):
    def test_single_module_run_and_failure_exit_code(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "repo"
        tests_dir = root / "tests"
        tests_dir.mkdir(parents=True)
        (tests_dir / "__init__.py").write_text("", encoding="utf-8")
        (tests_dir / "test_probe.py").write_text(textwrap.dedent("""
            import unittest

            class ProbeTests(unittest.TestCase):
                def test_ok(self):
                    self.assertEqual(2 + 2, 4)

                @unittest.skip("intentional")
                def test_skipped(self):
                    self.fail("never runs")
        """), encoding="utf-8")
        (tests_dir / "test_broken.py").write_text(textwrap.dedent("""
            import unittest

            class BrokenTests(unittest.TestCase):
                def test_fails(self):
                    self.assertEqual(1, 2)
        """), encoding="utf-8")

        tool = SOURCE / "tools" / "run_tests_parallel.py"
        ok = subprocess.run(
            [sys.executable, str(tool), "--root", str(root), "--workers", "2",
             "--pattern", "test_probe.py", "-v"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120,
        )
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        self.assertIn("modules=1", ok.stdout)
        self.assertIn("tests=2", ok.stdout)
        self.assertIn("failures=0", ok.stdout)
        self.assertIn("errors=0", ok.stdout)
        self.assertIn("skipped=1", ok.stdout)

        bad = subprocess.run(
            [sys.executable, str(tool), "--root", str(root), "--workers", "1",
             "--pattern", "test_broken.py"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120,
        )
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn("FAIL: tests.test_broken", bad.stdout)
        self.assertIn("failures=1", bad.stdout)


if __name__ == "__main__":
    unittest.main()
