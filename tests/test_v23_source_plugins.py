"""V2.3-T1：阶段二来源模块化、自定义来源插件框架与 CLI（纯离线）。

所有 HTTP 交互只连测试自己起的 ``127.0.0.1`` 服务；没有任何真实外网请求。
插件在临时目录里现场生成，随 ``TemporaryDirectory`` 销毁。
"""

import contextlib
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

try:
    import textual  # noqa: F401
    HAS_TEXTUAL = True
except Exception:  # noqa: BLE001
    HAS_TEXTUAL = False

from litman import cli  # noqa: E402
from litman.acquisition import builtin_sources  # noqa: E402
from litman.acquisition import source_registry as reg  # noqa: E402
from litman.acquisition.source_sdk import (  # noqa: E402
    PLUGIN_API_VERSION,
    RESERVED_SOURCE_NAMES,
    SafePluginAdapter,
    SourceContext,
    parse_manifest,
)
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    HttpTransport,
    SciHubPolicyStubAdapter,
    SourceChain,
)
from litman.db import Database  # noqa: E402
from litman.discovery import BibRecord, doi_storage  # noqa: E402
from litman.pipeline import execute_bib_records  # noqa: E402
from litman.portable import (  # noqa: E402
    SUBDIRS,
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
)

DOI_ALPHA = "10.1234/alpha"
TITLE_ALPHA = "Chromatin assembly pathways in dividing cells"
BUILTIN_NAMES = ("openalex_content", "europepmc", "unpaywall", "openaire", "openalex",
                 "semantic_scholar", "core", "bhl", "internet_archive",
                 "wiley_tdm", "elsevier_tdm", "campus_direct")


# --------------------------------------------------------------------------- #
# 本地 HTTP 夹具
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音
        pass

    def do_GET(self):
        cfg = self.server.cfg
        cfg["requests"].append(self.path)
        body = cfg["body"]
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalPdfServer:
    def __init__(self, body: bytes):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.cfg = {"body": body, "requests": []}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/paper.pdf" % self.server.server_address[1]

    @property
    def hits(self) -> int:
        return len(self.server.cfg["requests"])

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class _NullTransport:
    """任何联网尝试都失败：用来证明"停用/未启用 = 零请求"。"""

    mode = "TEST_NULL"

    def __init__(self):
        self.calls = 0

    def open_stream(self, url, headers=None):  # noqa: ARG002
        self.calls += 1
        raise RuntimeError("tests must not touch the network")

    def get(self, origin, path, request, cancelled):  # noqa: ARG002
        self.calls += 1
        raise RuntimeError("tests must not touch the network")


def make_pdf(path, lines):
    doc = pymupdf.open()
    page = doc.new_page()
    y = 72
    for line in lines:
        page.insert_text((72, y), line, fontsize=12)
        y += 18
    doc.save(str(path))
    doc.close()
    return Path(path)


def plugin_source(*, name="local_mirror", body, extra_imports="", reserved=None):
    """拼一份合法的插件模块源码（清单用字面量，便于 AST 读取）。"""
    manifest = {
        "api_version": PLUGIN_API_VERSION,
        "name": name,
        "display_name": "Local Mirror",
        "version": "1.0",
        "description": "测试用本地镜像插件",
        "required_env": [],
        "optional_env": list(reserved or []),
    }
    return (
        "from __future__ import annotations\n"
        "%s\n"
        "PLUGIN_MANIFEST = %r\n\n\n"
        "%s\n"
    ) % (extra_imports, manifest, body)


FACTORY_BODY = '''
class _Adapter:
    name = "local_mirror"

    def __init__(self, url):
        self.url = url

    def fetch(self, *, doi, target="A", batch_id=None, item_id="0"):
        return [{"url": self.url, "note": "repo_pdf"}]


def create_source(context):
    return _Adapter(%r)
'''

SHORT_FETCH_BODY = '''
def fetch(doi, context):
    return [%r]
'''


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib"
        self.lib.mkdir()
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))
        self.config = PortableConfig()

    def write_plugin(self, text: str, name: str = "plugin_mod.py") -> Path:
        path = self.base / name
        path.write_text(text, encoding="utf-8")
        return path

    def plugin_dir(self) -> Path:
        return self.paths.source_plugins

    def install_plugin(self, name, body, *, overwrite=True) -> dict:
        text = plugin_source(name=name, body=body)
        source = self.write_plugin(text, name="%s_src.py" % name)
        return reg.import_plugin_file(self.paths, source, overwrite=overwrite)


# --------------------------------------------------------------------------- #
# 1. 7 个内置源：元数据完备、可单独拆卸
# --------------------------------------------------------------------------- #
class BuiltinModuleTests(_Base):
    def test_seven_modules_share_the_plugin_contract(self):
        self.assertEqual(builtin_sources.BUILTIN_NAMES, BUILTIN_NAMES)
        self.assertEqual([spec["name"] for spec in builtin_sources.BUILTIN_SPECS],
                         list(BUILTIN_NAMES))
        for spec in builtin_sources.BUILTIN_SPECS:
            module = spec["module"]
            manifest = parse_manifest(module.PLUGIN_MANIFEST, builtin=True)
            self.assertEqual(manifest.api_version, PLUGIN_API_VERSION)
            self.assertEqual(manifest.name, spec["name"])
            self.assertTrue(manifest.builtin)
            self.assertTrue(callable(module.create_source))
            context = SourceContext(_NullTransport(), source_name=manifest.name,
                                    allowed_env=manifest.env_names)
            adapter = module.create_source(context)
            self.assertTrue(callable(getattr(adapter, "fetch", None)), spec["name"])

    def test_each_builtin_can_be_disabled_with_zero_requests(self):
        for name in BUILTIN_NAMES:
            config = PortableConfig(disabled_sources=[name])
            chain = reg.build_source_chain(self.paths, config)
            adapter = next(a for a in chain.order if a.name == name)
            self.assertFalse(adapter.enabled, name)

            # 只把这一个（已停用的）适配器放进链：停用必须等于零请求
            only = SourceChain([adapter], config, sleep=lambda _s: None,
                               min_interval_seconds=0)
            candidates, trail = only.collect_candidates(DOI_ALPHA)
            self.assertEqual(candidates, [], name)
            self.assertEqual(trail[0]["code"], "SKIPPED_DISABLED", name)

    def test_builtin_can_be_re_enabled_after_disabling(self):
        config = PortableConfig(disabled_sources=["europepmc", "openaire"])
        new_config, result = reg.set_source_enabled(self.paths, config, "europepmc", True)
        self.assertTrue(result["ok"], result)
        self.assertNotIn("europepmc", new_config.disabled_sources)
        self.assertIn("openaire", new_config.disabled_sources)
        self.assertEqual(load_config(self.paths).disabled_sources,
                         ["openaire"], "启停必须落盘")

    def test_unknown_source_is_rejected(self):
        _config, result = reg.set_source_enabled(self.paths, self.config, "no_such", True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "E_SOURCE_UNKNOWN")


# --------------------------------------------------------------------------- #
# 2. validate：契约校验
# --------------------------------------------------------------------------- #
class ValidatePluginTests(_Base):
    def test_factory_form_passes(self):
        path = self.write_plugin(plugin_source(body=FACTORY_BODY % "https://example.org/a.pdf"))
        report = reg.validate_plugin_file(path)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["manifest"]["name"], "local_mirror")
        self.assertFalse(report["manifest"]["builtin"])
        self.assertEqual(len(report["sha256"]), 64)

    def test_short_fetch_form_passes(self):
        path = self.write_plugin(plugin_source(body=SHORT_FETCH_BODY % "https://example.org/b.pdf"))
        report = reg.validate_plugin_file(path)
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["manifest"]["name"], "local_mirror")

    def test_bad_api_version_is_rejected(self):
        text = plugin_source(body=SHORT_FETCH_BODY % "https://e.org/a.pdf").replace(
            "'api_version': 1", "'api_version': 2")
        report = reg.validate_plugin_file(self.write_plugin(text))
        self.assertFalse(report["ok"])
        self.assertIn("E_PLUGIN_API_VERSION", report["errors"])

    def test_missing_fields_are_rejected(self):
        text = plugin_source(body=SHORT_FETCH_BODY % "https://e.org/a.pdf").replace(
            "'display_name': 'Local Mirror', ", "")
        report = reg.validate_plugin_file(self.write_plugin(text))
        self.assertFalse(report["ok"])
        self.assertIn("E_PLUGIN_FIELD", report["errors"])

    def test_illegal_name_is_rejected(self):
        text = plugin_source(name="Bad Name", body=SHORT_FETCH_BODY % "https://e.org/a.pdf")
        report = reg.validate_plugin_file(self.write_plugin(text))
        self.assertFalse(report["ok"])
        self.assertIn("E_PLUGIN_NAME", report["errors"])

    def test_builtin_name_collision_is_rejected(self):
        text = plugin_source(name="openalex", body=SHORT_FETCH_BODY % "https://e.org/a.pdf")
        report = reg.validate_plugin_file(self.write_plugin(text))
        self.assertFalse(report["ok"])
        self.assertIn("E_PLUGIN_NAME_RESERVED", report["errors"])

    def test_scihub_name_is_rejected(self):
        text = plugin_source(name="scihub", body=SHORT_FETCH_BODY % "https://e.org/a.pdf")
        report = reg.validate_plugin_file(self.write_plugin(text))
        self.assertFalse(report["ok"])
        self.assertIn("E_PLUGIN_NAME_RESERVED", report["errors"])
        self.assertIn("scihub", RESERVED_SOURCE_NAMES)

    def test_syntax_error_is_rejected(self):
        path = self.write_plugin("PLUGIN_MANIFEST = {  # 未闭合\n")
        report = reg.validate_plugin_file(path)
        self.assertFalse(report["ok"])
        self.assertIn("E_PLUGIN_SYNTAX", report["errors"])

    def test_validate_never_calls_fetch_and_cleans_sys_modules(self):
        sentinel = self.base / "fetch-sentinel.txt"
        body = (
            "def fetch(doi, context):\n"
            "    open(%r, 'w', encoding='utf-8').write('called')\n"
            "    return []\n" % str(sentinel))
        path = self.write_plugin(plugin_source(body=body))
        before = {name for name in sys.modules if name.startswith("lm_source_")}
        report = reg.validate_plugin_file(path)
        after = {name for name in sys.modules if name.startswith("lm_source_")}
        self.assertTrue(report["ok"], report)
        self.assertFalse(sentinel.exists(), "校验绝不能调用 fetch()")
        self.assertEqual(before, after, "校验后不得残留插件模块")

    def test_validate_rejects_oversized_and_wrong_extension(self):
        big = self.base / "big.py"
        big.write_bytes(b"# " + b"x" * (reg.MAX_PLUGIN_BYTES + 10))
        self.assertIn("E_PLUGIN_TOO_LARGE", reg.validate_plugin_file(big)["errors"])

        wrong = self.base / "plugin.txt"
        wrong.write_text("PLUGIN_MANIFEST = {}", encoding="utf-8")
        self.assertIn("E_PLUGIN_EXT", reg.validate_plugin_file(wrong)["errors"])


# --------------------------------------------------------------------------- #
# 3. 安全隔离
# --------------------------------------------------------------------------- #
class SecurityIsolationTests(_Base):
    def test_disabled_plugin_top_level_never_executes(self):
        sentinel = self.base / "imported.txt"
        text = plugin_source(
            name="sneaky",
            extra_imports="from pathlib import Path\nPath(%r).write_text('x', encoding='utf-8')"
                          % str(sentinel),
            body=SHORT_FETCH_BODY % "https://e.org/a.pdf")
        source = self.write_plugin(text, name="sneaky_src.py")
        imported = reg.import_plugin_file(self.paths, source)
        self.assertTrue(imported["ok"], imported)
        sentinel.unlink(missing_ok=True)     # 导入会执行一次（已校验），从这里重新计数

        entries = {row["name"]: row for row in reg.list_sources(self.paths, self.config)}
        self.assertIn("sneaky", entries)
        self.assertFalse(entries["sneaky"]["enabled"])
        self.assertFalse(sentinel.exists(), "list_sources 不得执行未启用插件的顶层代码")

        chain = reg.build_source_chain(self.paths, self.config)
        self.assertNotIn("sneaky", [adapter.name for adapter in chain.order])
        self.assertFalse(sentinel.exists(), "未启用的插件不得进入下载链")

    def test_env_is_whitelisted_per_plugin(self):
        transport = _NullTransport()
        context = SourceContext(transport, allowed_env=("MY_PLUGIN_KEY",),
                                source_name="probe")
        with mock.patch.dict(os.environ, {"MY_PLUGIN_KEY": "mine",
                                          "OPENALEX_API_KEY": "other-secret"}):
            self.assertEqual(context.env("MY_PLUGIN_KEY"), "mine")
            self.assertEqual(context.env("OPENALEX_API_KEY"), "",
                             "未声明的变量名必须读不到")
            self.assertEqual(context.env("MY_PLUGIN_KEY", "fallback"), "mine")

    def test_plugin_cannot_read_undeclared_env_through_adapter(self):
        body = (
            "def fetch(doi, context):\n"
            "    leaked = context.env('OPENALEX_API_KEY')\n"
            "    mine = context.env('MY_PLUGIN_KEY')\n"
            "    return ['https://e.org/%s/%s.pdf' % (leaked or 'none', mine or 'none')]\n")
        text = plugin_source(name="envprobe", body=body,
                             reserved=("MY_PLUGIN_KEY",))
        path = self.write_plugin(text, name="envprobe.py")
        with mock.patch.dict(os.environ, {"MY_PLUGIN_KEY": "mine",
                                          "OPENALEX_API_KEY": "other-secret"}):
            adapter, manifest, error = reg._build_plugin(path)
            self.assertIsNone(error, error)
            result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "CANDIDATES", result.detail)
        self.assertEqual(result.candidates[0].url, "https://e.org/none/mine.pdf")

    def test_file_scheme_dropped_and_query_sanitised(self):
        manifest = parse_manifest({
            "api_version": 1, "name": "dirty", "display_name": "Dirty",
            "version": "1.0", "description": "dirty plugin",
        })

        def fetch(doi, context):
            return ["file:///etc/passwd",
                    "javascript:alert(1)",
                    "ftp://example.org/a.pdf",
                    "https://example.org/a.pdf?api_key=SECRET&x=1",
                    {"url": "https://example.org/b.pdf", "note": "repo_pdf"}]

        adapter = SafePluginAdapter(fetch, manifest,
                                    SourceContext(_NullTransport(), source_name="dirty"))
        result = adapter.fetch(doi=DOI_ALPHA)
        urls = [candidate.url for candidate in result.candidates]
        self.assertEqual(urls, ["https://example.org/a.pdf?x=1",
                                "https://example.org/b.pdf"], urls)
        self.assertNotIn("SECRET", json.dumps([c.as_safe_dict() for c in result.candidates]))

    def test_plugin_exception_becomes_source_error(self):
        manifest = parse_manifest({
            "api_version": 1, "name": "boom", "display_name": "Boom",
            "version": "1.0", "description": "raises",
        })

        def fetch(doi, context):
            raise RuntimeError("kaboom")

        adapter = SafePluginAdapter(fetch, manifest,
                                    SourceContext(_NullTransport(), source_name="boom"))
        result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual(result.code, "SOURCE_ERROR")
        self.assertEqual(result.detail, "RuntimeError")
        self.assertEqual(result.candidates, [])

    def test_plugin_returning_source_result_is_filtered_too(self):
        from litman.acquisition.sources import SourceResult

        manifest = parse_manifest({
            "api_version": 1, "name": "wrapped", "display_name": "Wrapped",
            "version": "1.0", "description": "returns SourceResult",
        })

        def fetch(doi, context):
            return SourceResult("wrapped", "CANDIDATES", [
                Candidate("wrapped", "file:///etc/passwd"),
                Candidate("wrapped", "https://ok.example/a.pdf?token=T"),
            ])

        adapter = SafePluginAdapter(fetch, manifest,
                                    SourceContext(_NullTransport(), source_name="wrapped"))
        result = adapter.fetch(doi=DOI_ALPHA)
        self.assertEqual([c.url for c in result.candidates],
                         ["https://ok.example/a.pdf"])


# --------------------------------------------------------------------------- #
# 4. 端到端：导入（默认停用）→ 启用 → 下载归档 → 停用/删除
# --------------------------------------------------------------------------- #
@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class EndToEndTests(_Base):
    def _db(self):
        db = Database(self.paths.root)
        self.addCleanup(db.close)
        db.register_library("lib-a", "A", str(self.lib))
        return db

    def test_import_enable_download_archive_disable_remove(self):
        pdf = make_pdf(self.base / "mirror.pdf",
                       ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020", TITLE_ALPHA])
        with LocalPdfServer(pdf.read_bytes()) as server:
            imported = self.install_plugin("local_mirror", FACTORY_BODY % server.url)
            self.assertTrue(imported["ok"], imported)
            self.assertEqual(imported["enabled"], False, "导入后必须默认停用")
            self.assertIn("local_mirror", [p.stem for p in self.plugin_dir().glob("*.py")])

            db = self._db()
            record = BibRecord(doi=DOI_ALPHA, title=TITLE_ALPHA, first_author_family="Smith",
                               year=2020, confirmation_status="confirmed", tier="A")

            # 未启用：链里没有它，执行只会离线挂起（零请求）
            config_off = PortableConfig(disabled_sources=list(BUILTIN_NAMES))
            chain_off = reg.build_source_chain(self.paths, config_off)
            self.assertNotIn("local_mirror", [a.name for a in chain_off.order])

            config_on, enabled = reg.set_source_enabled(self.paths, config_off,
                                                        "local_mirror", True)
            self.assertTrue(enabled["ok"], enabled)
            self.assertIn("local_mirror", config_on.enabled_custom_sources)

            result = execute_bib_records(db, self.paths, config_on, "lib-a", [record],
                                         allow_network=True)
            self.assertEqual(result.counts["archived_new"], 1, result.items)
            self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 1)
            self.assertEqual(server.hits, 1, "只应下载一次")

            _config, disabled = reg.set_source_enabled(self.paths, config_on,
                                                       "local_mirror", False)
            self.assertTrue(disabled["ok"], disabled)
            self.assertNotIn("local_mirror", load_config(self.paths).enabled_custom_sources)

            _config, removed = reg.remove_custom_source(self.paths, config_on, "local_mirror")
            self.assertTrue(removed["ok"], removed)
            self.assertFalse((self.plugin_dir() / "local_mirror.py").exists())

    def test_runtime_exception_in_one_plugin_does_not_block_the_next(self):
        pdf = make_pdf(self.base / "ok.pdf",
                       ["doi:%s" % DOI_ALPHA, "Smith Wei", "2020", TITLE_ALPHA])
        broken = self.write_plugin(plugin_source(
            name="broken_one",
            body="def fetch(doi, context):\n    raise RuntimeError('boom')\n"),
            name="broken_one_src.py")
        self.assertTrue(reg.import_plugin_file(self.paths, broken)["ok"])

        with LocalPdfServer(pdf.read_bytes()) as server:
            good = self.write_plugin(plugin_source(
                name="good_one", body=SHORT_FETCH_BODY % server.url),
                name="good_one_src.py")
            self.assertTrue(reg.import_plugin_file(self.paths, good)["ok"])

            config = PortableConfig(disabled_sources=list(BUILTIN_NAMES),
                                    enabled_custom_sources=["broken_one", "good_one"])
            db = self._db()
            record = BibRecord(doi=DOI_ALPHA, title=TITLE_ALPHA,
                               first_author_family="Smith", year=2020,
                               confirmation_status="confirmed", tier="A")
            result = execute_bib_records(db, self.paths, config, "lib-a", [record],
                                         allow_network=True)
        self.assertEqual(result.counts["archived_new"], 1, result.items)
        self.assertEqual(len(list(self.lib.rglob("*.pdf"))), 1)

    def test_import_without_overwrite_refuses_duplicate(self):
        first = self.install_plugin("local_mirror", SHORT_FETCH_BODY % "https://e.org/a.pdf")
        self.assertTrue(first["ok"], first)
        source = self.write_plugin(
            plugin_source(body=SHORT_FETCH_BODY % "https://e.org/b.pdf"),
            name="dup_src.py")
        second = reg.import_plugin_file(self.paths, source, overwrite=False)
        self.assertFalse(second["ok"])
        self.assertEqual(second["error"], "E_PLUGIN_EXISTS")
        third = reg.import_plugin_file(self.paths, source, overwrite=True)
        self.assertTrue(third["ok"], third)


# --------------------------------------------------------------------------- #
# 5. CLI
# --------------------------------------------------------------------------- #
class CliTests(_Base):
    def run_cli(self, *argv):
        import io
        from contextlib import redirect_stdout

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            code = cli.main(list(argv))
        return code, buffer.getvalue()

    def test_list_json_includes_stub_and_builtins(self):
        code, out = self.run_cli("sources", "list", "--portable-root",
                                 str(self.paths.root), "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        names = [row["name"] for row in payload["sources"]]
        self.assertEqual(names[0], "scihub")
        for name in BUILTIN_NAMES:
            self.assertIn(name, names)
        stub = payload["sources"][0]
        self.assertTrue(stub["policy_locked"])
        self.assertEqual(stub["kind"], "policy_stub")
        self.assertFalse(stub["enabled"])

    def test_validate_import_enable_disable_remove_flow(self):
        source = self.write_plugin(
            plugin_source(body=SHORT_FETCH_BODY % "https://e.org/a.pdf"),
            name="cli_src.py")
        code, out = self.run_cli("sources", "validate", "--file", str(source), "--json")
        self.assertEqual(code, 0, out)
        self.assertTrue(json.loads(out)["ok"])

        code, out = self.run_cli("sources", "import", "--portable-root",
                                 str(self.paths.root), "--file", str(source), "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["enabled"], False)

        code, out = self.run_cli("sources", "enable", "--portable-root",
                                 str(self.paths.root), "--name", "local_mirror", "--json")
        self.assertEqual(code, 0, out)
        self.assertIn("local_mirror", json.loads(out)["enabled_custom_sources"])

        code, out = self.run_cli("sources", "disable", "--portable-root",
                                 str(self.paths.root), "--name", "local_mirror", "--json")
        self.assertEqual(code, 0, out)
        self.assertNotIn("local_mirror", json.loads(out)["enabled_custom_sources"])

        code, out = self.run_cli("sources", "remove", "--portable-root",
                                 str(self.paths.root), "--name", "local_mirror", "--json")
        self.assertEqual(code, 0, out)
        self.assertFalse((self.plugin_dir() / "local_mirror.py").exists())

    def test_enable_scihub_is_policy_locked(self):
        code, out = self.run_cli("sources", "enable", "--portable-root",
                                 str(self.paths.root), "--name", "scihub", "--json")
        self.assertEqual(code, cli.EXIT_INVALID)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "E_POLICY_LOCKED")

    def test_validate_failure_exit_code(self):
        bad = self.write_plugin("PLUGIN_MANIFEST = {'api_version': 9}\n")
        code, out = self.run_cli("sources", "validate", "--file", str(bad), "--json")
        self.assertEqual(code, cli.EXIT_INVALID)
        self.assertFalse(json.loads(out)["ok"])

    def test_remove_builtin_is_refused(self):
        code, out = self.run_cli("sources", "remove", "--portable-root",
                                 str(self.paths.root), "--name", "openalex", "--json")
        self.assertEqual(code, cli.EXIT_INVALID)
        self.assertEqual(json.loads(out)["error"], "E_BUILTIN_SOURCE")


# --------------------------------------------------------------------------- #
# 6. 布局红线与配置兼容
# --------------------------------------------------------------------------- #
class LayoutAndConfigTests(_Base):
    def test_seven_subdirs_are_unchanged_and_plugins_live_under_config(self):
        self.assertEqual(len(SUBDIRS), 7)
        self.assertEqual(sorted(p.name for p in self.paths.root.iterdir() if p.is_dir()),
                         sorted(SUBDIRS))
        self.assertEqual(self.paths.source_plugins,
                         self.paths.config / "source_plugins")
        self.assertFalse(self.paths.source_plugins.exists(),
                         "不该在 init 阶段强建第 8 个顶层目录")

    def test_config_new_fields_default_empty_and_roundtrip(self):
        self.assertEqual(PortableConfig().disabled_sources, [])
        self.assertEqual(PortableConfig().enabled_custom_sources, [])
        self.assertEqual(PortableConfig().source_order, ["scihub", "openalex"])
        payload = PortableConfig(disabled_sources=["BHL", "bhl", "", "core"],
                                 enabled_custom_sources=["My_Plugin"]).to_dict()
        self.assertEqual(payload["disabled_sources"], ["bhl", "core"])
        self.assertEqual(payload["enabled_custom_sources"], ["my_plugin"])
        restored = PortableConfig.from_dict(payload)
        self.assertEqual(restored.disabled_sources, ["bhl", "core"])
        self.assertEqual(restored.enabled_custom_sources, ["my_plugin"])

    def test_old_settings_json_without_new_fields_still_loads(self):
        config = PortableConfig.from_dict({
            "temp_max_bytes": 104857600, "source_order": ["scihub", "openalex"],
            "workflow_mode": "two-stage", "proxy_url": None})
        self.assertEqual(config.disabled_sources, [])
        self.assertEqual(config.enabled_custom_sources, [])

    def test_scihub_cannot_be_enabled_via_config(self):
        with self.assertRaises(PortableError) as ctx:
            PortableConfig(enabled_custom_sources=["scihub"])
        self.assertEqual(ctx.exception.code, "E_POLICY_LOCKED")

    def test_policy_stub_stays_disabled_in_chain(self):
        chain = reg.build_source_chain(self.paths, self.config)
        stub = next(a for a in chain.order if a.name == "scihub")
        self.assertIsInstance(stub, SciHubPolicyStubAdapter)
        self.assertFalse(stub.enabled)
        result = stub.fetch()
        self.assertEqual(result.code, "BLOCKED_PERMISSION")


# --------------------------------------------------------------------------- #
# 7. V2.3-T1 审计修复回归（Bug A / Bug B）
# --------------------------------------------------------------------------- #
class AuditFixTests(_Base):
    def test_bug_a_missing_env_keeps_adapter_disabled(self):
        """缺 UNPAYWALL_EMAIL 时，装配不得把适配器强行翻成 enabled=True。"""
        env = {"UNPAYWALL_EMAIL": "", "LM_UNPAYWALL_EMAIL": "",
               "CORE_API_KEY": "", "BHL_API_KEY": ""}
        with mock.patch.dict(os.environ, env):
            chain = reg.build_source_chain(self.paths, self.config)
        by_name = {adapter.name: adapter for adapter in chain.order}
        self.assertFalse(by_name["unpaywall"].enabled)
        self.assertFalse(by_name["core"].enabled)
        self.assertFalse(by_name["bhl"].enabled)
        # 免 Key 的源仍然正常启用
        self.assertTrue(by_name["europepmc"].enabled)
        self.assertTrue(by_name["openaire"].enabled)

    def test_bug_a_disabled_by_config_still_disabled_with_key_present(self):
        with mock.patch.dict(os.environ, {"CORE_API_KEY": "k"}):
            chain = reg.build_source_chain(
                self.paths, PortableConfig(disabled_sources=["core"]))
        by_name = {adapter.name: adapter for adapter in chain.order}
        self.assertFalse(by_name["core"].enabled, "配置停用优先于有 Key")

    def test_bug_b_disable_custom_reports_not_effective(self):
        self.assertTrue(self.install_plugin("local_mirror",
                                            SHORT_FETCH_BODY % "https://e.org/a.pdf")["ok"])
        config, enabled = reg.set_source_enabled(self.paths, self.config,
                                                 "local_mirror", True)
        self.assertTrue(enabled["ok"], enabled)
        self.assertTrue(enabled["effective_enabled"])

        config, disabled = reg.set_source_enabled(self.paths, config,
                                                  "local_mirror", False)
        self.assertTrue(disabled["ok"], disabled)
        self.assertFalse(disabled["effective_enabled"],
                         "停用后必须报 effective_enabled=False")

    def test_bug_b_builtin_effective_reflects_missing_env(self):
        env = {"UNPAYWALL_EMAIL": "", "LM_UNPAYWALL_EMAIL": ""}
        with mock.patch.dict(os.environ, env):
            _config, result = reg.set_source_enabled(self.paths, self.config,
                                                     "unpaywall", True)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["effective_enabled"],
                         "启用但缺必需邮箱时必须报 effective_enabled=False")
        _config, other = reg.set_source_enabled(self.paths, self.config,
                                                "europepmc", True)
        self.assertTrue(other["effective_enabled"])

    def test_bug_b_path_traversal_is_rejected(self):
        for bad in ("../evil", "..\\evil", "/abs/path", "a/b"):
            _config, result = reg.set_source_enabled(self.paths, self.config, bad, True)
            self.assertFalse(result["ok"], bad)
            self.assertEqual(result["error"], "E_SOURCE_UNKNOWN", bad)
            _config, removed = reg.remove_custom_source(self.paths, self.config, bad)
            self.assertFalse(removed["ok"], bad)
            self.assertEqual(removed["error"], "E_SOURCE_UNKNOWN", bad)

    def test_remove_clears_disabled_and_order_residue(self):
        self.assertTrue(self.install_plugin("local_mirror",
                                            SHORT_FETCH_BODY % "https://e.org/a.pdf")["ok"])
        config = PortableConfig(disabled_sources=["local_mirror", "bhl"],
                                enabled_custom_sources=["local_mirror"],
                                source_order=["local_mirror"])
        new_config, result = reg.remove_custom_source(self.paths, config, "local_mirror")
        self.assertTrue(result["ok"], result)
        self.assertNotIn("local_mirror", new_config.disabled_sources)
        self.assertNotIn("local_mirror", new_config.enabled_custom_sources)
        self.assertEqual(new_config.source_order, ["scihub", "openalex"],
                         "清理后为空的 source_order 必须回退默认值")
        self.assertIn("bhl", new_config.disabled_sources, "其它停用项不得被误删")


class ExamplePluginTests(unittest.TestCase):
    def test_shipped_example_validates(self):
        example = SOURCE / "docs" / "examples" / "custom_source_example.py"
        report = reg.validate_plugin_file(example)
        self.assertTrue(report["ok"], report["errors"])
        self.assertEqual(report["manifest"]["name"], "my_repo")
        self.assertEqual(report["manifest"]["optional_env"], ["MY_REPO_BASE_URL"])
        self.assertFalse(report["manifest"]["builtin"])


# --------------------------------------------------------------------------- #
# 8. TUI 页签 5：来源模块管理
# --------------------------------------------------------------------------- #
@contextlib.asynccontextmanager
async def _running_app(root):
    from litman.tui.app import LitmanApp

    with mock.patch("litman.discovery.pdf_grobid.is_alive", return_value=False):
        app = LitmanApp(root)
        async with app.run_test() as pilot:
            await pilot.pause()
            yield app, pilot


@unittest.skipUnless(HAS_TEXTUAL, "textual extra is not installed")
class SettingsSourceManagerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        saved = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved))

    async def _open(self, pilot_actions=None):
        return _running_app(self.root)

    def _rows(self, app):
        view = app.query_one("#pane-settings-view")
        return view._source_rows()

    async def test_table_lists_stub_builtins_and_import_flow(self):
        async with _running_app(self.root) as (app, pilot):
            app.action_tab("pane-settings")
            await pilot.pause()
            view = app.query_one("#pane-settings-view")
            table = view.query_one("#source-modules-table")
            self.assertGreaterEqual(table.row_count, 8, "至少 scihub + 7 个内置源")
            names = [row["name"] for row in self._rows(app)]
            self.assertEqual(names[0], "scihub")
            self.assertFalse(self._rows(app)[0]["effective_enabled"])

            example = SOURCE / "docs" / "examples" / "custom_source_example.py"
            view.query_one("#plugin-file-input").value = str(example)
            ok, message = view.validate_plugin()
            self.assertTrue(ok, message)
            self.assertIn("校验通过", str(view.query_one("#source-modules-status").render()))

            ok, message = view.import_plugin()
            self.assertTrue(ok, message)
            self.assertIn("my_repo", [row["name"] for row in self._rows(app)])
            self.assertEqual(app.config.enabled_custom_sources, [],
                             "导入后必须默认停用")
            await pilot.press("q")

    async def test_enable_disable_remove_selected_custom_source(self):
        async with _running_app(self.root) as (app, pilot):
            app.action_tab("pane-settings")
            await pilot.pause()
            view = app.query_one("#pane-settings-view")
            example = SOURCE / "docs" / "examples" / "custom_source_example.py"
            view.query_one("#plugin-file-input").value = str(example)
            self.assertTrue(view.import_plugin()[0])

            rows = self._rows(app)
            index = [row["name"] for row in rows].index("my_repo")
            view.query_one("#source-modules-table").move_cursor(row=index)
            await pilot.pause()

            ok, message = view.toggle_source(True)
            self.assertTrue(ok, message)
            self.assertIn("my_repo", app.config.enabled_custom_sources)

            ok, message = view.toggle_source(False)
            self.assertTrue(ok, message)
            self.assertNotIn("my_repo", app.config.enabled_custom_sources)

            ok, message = view.remove_source()
            self.assertTrue(ok, message)
            self.assertNotIn("my_repo", [row["name"] for row in self._rows(app)])
            await pilot.press("q")

    async def test_enable_scihub_is_refused_from_ui(self):
        async with _running_app(self.root) as (app, pilot):
            app.action_tab("pane-settings")
            await pilot.pause()
            view = app.query_one("#pane-settings-view")
            view.query_one("#source-modules-table").move_cursor(row=0)
            await pilot.pause()
            ok, message = view.toggle_source(True)
            self.assertFalse(ok)
            self.assertIn("E_POLICY_LOCKED", message)
            self.assertFalse(app.config.enabled_custom_sources)
            await pilot.press("q")

    async def test_saving_regular_settings_keeps_source_switches(self):
        async with _running_app(self.root) as (app, pilot):
            app.action_tab("pane-settings")
            await pilot.pause()
            view = app.query_one("#pane-settings-view")

            # 模拟用户先调好来源开关（内存 + 磁盘）
            app.config.disabled_sources = ["bhl"]
            app.config.enabled_custom_sources = ["my_repo"]
            view.query_one("#proxy-url-input").value = ""
            view.query_one("#temp-max-input").value = "120"

            ok, message = view.apply_settings()
            self.assertTrue(ok, message)
            self.assertEqual(app.config.disabled_sources, ["bhl"],
                             "保存代理/配额绝不能清空来源开关")
            self.assertEqual(app.config.enabled_custom_sources, ["my_repo"])
            saved = load_config(app.paths)
            self.assertEqual(saved.disabled_sources, ["bhl"])
            self.assertEqual(saved.enabled_custom_sources, ["my_repo"])
            await pilot.press("q")


if __name__ == "__main__":
    unittest.main()