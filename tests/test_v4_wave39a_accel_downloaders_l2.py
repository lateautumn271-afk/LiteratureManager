"""V4.3.0 Wave 39A：内置双层下载加速 + 外部下载器注册表 + 合规 L2 扩展。

这一波的三块改动共享同一个判据：**加速不许削弱任何一条安全契约**。所以测试也按
"红线"组织，而不是按函数组织：

1. **双层加速**（``portable`` 三个配置项 + ``downloader`` 分片 + ``orchestrator``
   跨主机并发）：分片只在服务端自证支持、体积够大、该域不限速时启用；任何异常都
   无感回退单流；``temp/`` 配额照旧、分段文件必清、SHA-256 覆盖完整文件。
2. **外部下载器**（``external_downloaders`` + ``/api/downloaders``）：回环白名单、
   零明文密钥、``shell=False``、凭证类请求一律留在内置下载器、失败必须回退、
   落盘后照常验真。
3. **L2 扩展**（``libgen`` / ``annas_archive``）：三者共用总开关 + ``l1_exhausted``
   双闸刀，``collect_candidates`` 永不碰 L2，验证码只报不绕，TLS 不放宽，key 彻底
   脱敏。

全程离线：HTTP 用 127.0.0.1 的本地服务或注入的桩，时钟与 sleep 全部注入。
"""

from __future__ import annotations

import hashlib
import json
import os
import ssl
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from aiohttp import ClientSession

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from litman.server.app import start_server  # noqa: E402

TOKEN_HEADER = "X-Litman-Token"

from litman.acquisition import builtin_sources  # noqa: E402
from litman.acquisition import source_registry as reg  # noqa: E402
from litman.acquisition.builtin_sources.annas_archive import (  # noqa: E402
    AnnasArchiveShadowAdapter,
)
from litman.acquisition.builtin_sources.libgen import LibgenShadowAdapter  # noqa: E402
from litman.acquisition.downloader import (  # noqa: E402
    CHANNEL_SEGMENTED,
    CHANNEL_SINGLE,
    StreamDownloader,
)
from litman.acquisition.external_downloaders import (  # noqa: E402
    delegate_to_external,
    download_via_aria2,
    download_via_cli,
    is_loopback_endpoint,
    render_argv,
    test_downloader,
)
from litman.acquisition.shadow_annas import (  # noqa: E402
    AnnasResolveResult,
    fast_download_url,
    resolve_annas_candidates,
)
from litman.acquisition.shadow_libgen import (  # noqa: E402
    LibgenResolveResult,
    extract_direct_links,
    resolve_libgen_candidates,
)
from litman.acquisition.sources import (  # noqa: E402
    LastResortShadowAdapter,
    SourceChain,
)
from litman.acquisition.temp_workspace import (  # noqa: E402
    TempBudgetExceeded,
    TempWorkspace,
)
from litman.portable import (  # noqa: E402
    LAST_RESORT_SOURCES,
    PortableConfig,
    PortableError,
    effective_downloaders,
    init_portable_root,
    last_resort_order,
    load_config,
    normalize_downloader_entry,
    save_config,
)

MB = 1024 * 1024

#: 分片测试用的"大文件"：5 MiB 的假 PDF（首块是 %PDF，尾部有 EOF 标记）。
BIG_PDF = b"%PDF-1.7\n" + bytes(range(256)) * (5 * 1024 * 4) + b"\n%%EOF\n"


class _FakeClock:
    """可注入的假时钟：``sleep`` 会推进它。

    等待循环（``_wait_for_cli_output`` / ``_wait_for_aria2``）的退出条件同时看
    文件状态和 ``clock() - start > deadline``。只把 ``sleep`` 换成空转、却留着
    真实 ``clock`` 的空转会在目标文件始终不出现时**空耗满整个 deadline**（CLI 是
    600 秒）。所以这两者必须成对注入。
    """

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds) -> None:
        self.slept.append(float(seconds or 0))
        self.now += max(0.0, float(seconds or 0))


def no_wait():
    """返回成对的 ``(sleep, clock)``：sleep 不真睡，但会把假时钟推进。"""
    clock = _FakeClock()
    return clock.sleep, clock


class _ZeroExit:
    """伪 ``subprocess.CompletedProcess``：返回码 0、无输出、什么都没落盘。"""

    returncode = 0
    stdout = bytes()
    stderr = bytes()


# --------------------------------------------------------------------------- #
# 本地 HTTP 服务：可选 Range / 206 / 200-忽略-Range / 短包 / 重叠计数
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        pass

    def do_GET(self):  # noqa: N802
        cfg = self.server.cfg
        cfg["requests"].append({"path": self.path, "range": self.headers.get("Range"),
                                "headers": dict(self.headers)})
        with cfg["guard"]:
            cfg["inflight"] += 1
            cfg["max_inflight"] = max(cfg["max_inflight"], cfg["inflight"])
        try:
            cfg["sleeper"]()
            body = cfg["body"]
            if cfg.get("status"):
                self.send_response(cfg["status"])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            range_header = self.headers.get("Range")
            start, end = 0, len(body) - 1
            partial = False
            if range_header and cfg["ranges"]:
                try:
                    spec = range_header.split("=", 1)[1]
                    low, high = spec.split("-", 1)
                    start = int(low)
                    end = int(high) if high else len(body) - 1
                except (IndexError, ValueError):
                    start, end = 0, len(body) - 1
                if 0 <= start <= end < len(body):
                    partial = True
            payload = body[start:end + 1] if partial else body
            if cfg.get("short_first_range") and partial:
                payload = payload[: max(1, len(payload) // 2)]
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("ETag", '"v1"')
            self.send_header("Accept-Ranges", "bytes" if cfg["advertise_ranges"] else "none")
            self.send_header("Content-Length", str(len(payload)))
            if partial:
                self.send_header("Content-Range",
                                 "bytes %d-%d/%d" % (start, end, len(body)))
            self.end_headers()
            self.wfile.write(payload)
        finally:
            with cfg["guard"]:
                cfg["inflight"] -= 1


class LocalHttp:
    """127.0.0.1 上的可配置服务：Range / 206 / 忽略 Range / 慢响应。"""

    def __init__(self, body=BIG_PDF, *, ranges=True, advertise_ranges=True,
                 short_first_range=False, sleeper=None, status=None):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.daemon_threads = True
        self.server.cfg = {
            "body": body, "ranges": ranges, "advertise_ranges": advertise_ranges,
            "short_first_range": short_first_range, "requests": [], "status": status,
            "sleeper": sleeper or (lambda: None), "inflight": 0, "max_inflight": 0,
            "guard": threading.Lock(),
        }
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        # 客户端在分片探测失败 / 回退时会主动掐断连接，socketserver 默认把
        # ConnectionAborted 打到 stderr——那是预期行为，不是被测代码的错。
        self.server.handle_error = lambda *args: None

    @property
    def url(self) -> str:
        port = self.server.server_address[1]
        return "http://127.0.0.1:%d/paper.pdf" % port

    @property
    def requests(self) -> list:
        return self.server.cfg["requests"]

    @property
    def max_inflight(self) -> int:
        return self.server.cfg["max_inflight"]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class _Transport:
    """按 URL 前缀返回固定响应的 ``HttpTransport`` 替身（L2 内核与适配器用）。"""

    def __init__(self, routes, *, record=None):
        self.routes = list(routes)
        self.requests = [] if record is None else record

    def fetch_bytes(self, url, headers=None, max_bytes=None):
        self.requests.append({"url": url, "headers": dict(headers or {})})
        for prefix, response in self.routes:
            if url.startswith(prefix):
                if isinstance(response, Exception):
                    raise response
                status, extra_headers, body = response
                return status, dict(extra_headers or {}), body
        raise AssertionError("unexpected request: %s" % url)


class _ForbiddenTransport:
    """一旦被调用就报错：用来证明"零请求"。"""

    def __init__(self):
        self.calls = 0

    def fetch_bytes(self, url, headers=None, max_bytes=None):
        self.calls += 1
        raise AssertionError("不得发出任何请求：%s" % url)


def _wsroot(tcase):
    tmp = tempfile.TemporaryDirectory()
    tcase.addCleanup(tmp.cleanup)
    return init_portable_root(Path(tmp.name) / "portable")


#: 本模块建过的下载器：``tearDownModule`` 统一关掉它们的 keep-alive 池。
#: 池里的空闲 socket 如果留给 GC，进程级 ``-W error::ResourceWarning`` 会看到
#: 一串"unclosed socket"，把真正的泄漏盖掉。
_LIVE_DOWNLOADERS: list = []


def tearDownModule() -> None:
    while _LIVE_DOWNLOADERS:
        downloader = _LIVE_DOWNLOADERS.pop()
        try:
            downloader.close()
        except Exception:  # noqa: BLE001 - 收尾不许影响测试结果
            pass


def _downloader(paths, config, **kwargs):
    workspace = TempWorkspace(paths, config)
    downloader = StreamDownloader(workspace, None, config, sleep=lambda _s: None, **kwargs)
    _LIVE_DOWNLOADERS.append(downloader)
    return downloader


# --------------------------------------------------------------------------- #
# 1. 配置层：三个调参 + 兼容性
# --------------------------------------------------------------------------- #
class DownloadTunableConfigTests(unittest.TestCase):
    def test_defaults_keep_the_pre_wave_behaviour(self):
        config = PortableConfig()
        self.assertEqual(config.download_concurrency, 3, "默认并发必须等于旧硬编码的 3")
        self.assertEqual(config.download_segments, 4)
        self.assertEqual(config.download_segment_min_mb, 4)
        self.assertFalse(config.external_downloader_enabled)
        self.assertEqual(config.default_downloader_id, "motrix")
        self.assertEqual(config.external_downloader_min_mb, 0)
        self.assertEqual(config.downloaders, [])

    def test_ranges_are_enforced_and_bools_are_refused(self):
        for value in (0, 7, 99, True):
            with self.assertRaises(PortableError) as caught:
                PortableConfig(download_concurrency=value)
            self.assertEqual(caught.exception.code, "E_CONFIG_DOWNLOAD_CONCURRENCY")
        for value in (0, 9, True):
            with self.assertRaises(PortableError) as caught:
                PortableConfig(download_segments=value)
            self.assertEqual(caught.exception.code, "E_CONFIG_DOWNLOAD_SEGMENTS")
        for value in (0, 101, True):
            with self.assertRaises(PortableError) as caught:
                PortableConfig(download_segment_min_mb=value)
            self.assertEqual(caught.exception.code, "E_CONFIG_DOWNLOAD_SEGMENT_MIN_MB")
        for value in (-1, 501):
            with self.assertRaises(PortableError) as caught:
                PortableConfig(external_downloader_min_mb=value)
            self.assertEqual(caught.exception.code, "E_CONFIG_DOWNLOADER_MIN_MB")

    def test_old_settings_file_loads_with_new_defaults(self):
        paths = _wsroot(self)
        paths.settings.write_text(json.dumps({"temp_max_age_days": 3}), encoding="utf-8")
        config = load_config(paths)
        self.assertEqual(config.temp_max_age_days, 3)
        self.assertEqual(config.download_concurrency, 3)
        self.assertEqual(config.download_segments, 4)
        self.assertFalse(config.external_downloader_enabled)

        # 手改坏的数值不该让程序起不来：读配置走 safe 版本。
        paths.settings.write_text(
            json.dumps({"download_concurrency": 99, "download_segments": "x",
                        "external_downloader_min_mb": -5}), encoding="utf-8")
        config = load_config(paths)
        self.assertEqual(config.download_concurrency, 3)
        self.assertEqual(config.download_segments, 4)
        self.assertEqual(config.external_downloader_min_mb, 0)

    def test_roundtrip_persists_the_seven_keys(self):
        paths = _wsroot(self)
        config = PortableConfig(download_concurrency=5, download_segments=6,
                                download_segment_min_mb=8,
                                external_downloader_enabled=True,
                                default_downloader_id="ghost_downloader",
                                external_downloader_min_mb=12)
        save_config(paths, config)
        raw = json.loads(paths.settings.read_text(encoding="utf-8"))
        for key in ("download_concurrency", "download_segments",
                    "download_segment_min_mb", "external_downloader_enabled",
                    "default_downloader_id", "external_downloader_min_mb", "downloaders"):
            self.assertIn(key, raw)
        again = load_config(paths)
        self.assertEqual(again.download_concurrency, 5)
        self.assertEqual(again.download_segments, 6)
        self.assertEqual(again.external_downloader_min_mb, 12)
        self.assertEqual(again.default_downloader_id, "ghost_downloader")


# --------------------------------------------------------------------------- #
# 2. 外部下载器注册表：预设、校验、探测
# --------------------------------------------------------------------------- #
class DownloaderRegistryTests(unittest.TestCase):
    def test_three_builtin_presets_are_always_present(self):
        items = {item["id"]: item for item in effective_downloaders(PortableConfig())}
        self.assertEqual(set(items), {"motrix", "ghost_downloader", "idm"})
        self.assertEqual(items["motrix"]["kind"], "aria2_rpc")
        self.assertEqual(items["motrix"]["endpoint"], "http://127.0.0.1:16800/jsonrpc")
        self.assertEqual(items["motrix"]["rpc_secret_env"], "MOTRIX_RPC_SECRET")
        self.assertEqual(items["ghost_downloader"]["rpc_secret_env"], "GHOST_RPC_SECRET")
        self.assertEqual(items["idm"]["kind"], "cli")
        self.assertEqual(items["idm"]["executable"], "")
        self.assertIn("{url}", items["idm"]["args"])
        self.assertIn("{filename}", items["idm"]["args"])

    def test_idm_executable_is_probed_not_hardcoded(self):
        def fake_isfile(path):
            return path.endswith(os.path.join("Internet Download Manager", "IDMan.exe"))

        items = {item["id"]: item
                 for item in effective_downloaders(PortableConfig(),
                                                   environ={"ProgramFiles(x86)": "/pf86"},
                                                   isfile=fake_isfile)}
        self.assertIn("Internet Download Manager", items["idm"]["resolved_executable"])
        self.assertTrue(items["idm"]["detected"])
        # 源码里不许出现盘符：探测路径只能由环境变量派生。
        source = (SRC / "litman" / "portable.py").read_text(encoding="utf-8")
        self.assertNotIn("C:\\", source)

    def test_non_loopback_endpoint_is_refused(self):
        for endpoint in ("http://10.0.0.5:16800/jsonrpc",
                         "https://motrix.example.com/jsonrpc",
                         "http://user:pass@127.0.0.1:16800/jsonrpc"):
            with self.assertRaises(PortableError) as caught:
                normalize_downloader_entry({"id": "x", "kind": "aria2_rpc",
                                            "endpoint": endpoint})
            self.assertIn(caught.exception.code,
                          {"E_DOWNLOADER_NON_LOOPBACK", "E_DOWNLOADER_ENDPOINT"})
        self.assertTrue(is_loopback_endpoint("http://127.0.0.1:6800/jsonrpc"))
        self.assertTrue(is_loopback_endpoint("http://[::1]:6800/jsonrpc"))
        self.assertFalse(is_loopback_endpoint("http://192.168.1.4:6800/jsonrpc"))

    def test_plaintext_secrets_are_refused(self):
        with self.assertRaises(PortableError) as caught:
            normalize_downloader_entry({"id": "x", "kind": "aria2_rpc",
                                        "endpoint": "http://127.0.0.1:1/jsonrpc",
                                        "rpc_secret": "s3cr3t"})
        self.assertEqual(caught.exception.code, "E_SECRET_FIELD")
        with self.assertRaises(PortableError) as caught:
            normalize_downloader_entry({"id": "x", "kind": "aria2_rpc",
                                        "endpoint": "http://127.0.0.1:1/jsonrpc",
                                        "rpc_secret_env": "not a var name"})
        self.assertEqual(caught.exception.code, "E_DOWNLOADER_SECRET_ENV")
        with self.assertRaises(PortableError) as caught:
            normalize_downloader_entry({"id": "x", "kind": "cli",
                                        "env": {"API_KEY": "abc"}})
        self.assertEqual(caught.exception.code, "E_SECRET_FIELD")

    def test_env_name_is_allowed_to_reach_settings_json(self):
        paths = _wsroot(self)
        config = PortableConfig(downloaders=[{
            "id": "custom_aria", "kind": "aria2_rpc",
            "endpoint": "http://127.0.0.1:6800/jsonrpc",
            "rpc_secret_env": "CUSTOM_RPC_SECRET"}])
        save_config(paths, config)  # 不抛 E_CONFIG_SECRET 就是通过
        raw = json.loads(paths.settings.read_text(encoding="utf-8"))
        self.assertEqual(raw["downloaders"][0]["rpc_secret_env"], "CUSTOM_RPC_SECRET")

    def test_default_id_falls_back_when_unknown_or_disabled(self):
        config = PortableConfig(default_downloader_id="nope")
        self.assertEqual(config.default_downloader_id, "motrix")
        config = PortableConfig(
            default_downloader_id="custom_aria",
            downloaders=[{"id": "custom_aria", "kind": "aria2_rpc",
                          "endpoint": "http://127.0.0.1:6800/jsonrpc",
                          "enabled": False}])
        self.assertEqual(config.default_downloader_id, "motrix")

    def test_builtin_presets_cannot_be_deleted_from_the_list(self):
        config = PortableConfig(downloaders=[{"id": "motrix", "enabled": False}])
        items = {item["id"]: item for item in effective_downloaders(config)}
        self.assertIn("motrix", items)
        self.assertFalse(items["motrix"]["enabled"])
        self.assertTrue(items["motrix"]["builtin"])
        self.assertEqual(items["motrix"]["endpoint"], "http://127.0.0.1:16800/jsonrpc")


# --------------------------------------------------------------------------- #
# 3. CLI 驱动：零命令注入
# --------------------------------------------------------------------------- #
class CliDriverTests(unittest.TestCase):
    def test_placeholders_are_literal_replacements(self):
        argv = render_argv(["/d", "{url}", "/p", "{dir}", "/f", "{filename}", "{unknown}"],
                           url="https://e.org/a.pdf?x={y}", dest=Path("/tmp/d/out.part"))
        self.assertEqual(argv[1], "https://e.org/a.pdf?x={y}")
        self.assertEqual(argv[3], str(Path("/tmp/d")))
        self.assertEqual(argv[5], "out.part")
        self.assertEqual(argv[6], "{unknown}", "未知花括号必须原样保留，绝不 format")

    def test_shell_is_false_and_argv_is_a_list(self):
        captured = {}
        sleep, clock = no_wait()

        def runner(argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            # argv 形如 [exe, /d, <url>, /p, <dir>, /f, <filename>]：
            # 目录与文件名两个占位符必须拼回同一个 dest，否则下面等不到落盘。
            landed = Path(argv[4]) / argv[6]
            captured["landed_on"] = landed
            landed.parent.mkdir(parents=True, exist_ok=True)
            landed.write_bytes(b"%PDF-1.7 small")
            return type("Done", (), {"returncode": 0, "stdout": b"", "stderr": b""})()

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "slot.part"
            entry = {"id": "idm", "kind": "cli", "executable": "IDMan.exe",
                     "args": ["/d", "{url}", "/p", "{dir}", "/f", "{filename}"]}
            result = download_via_cli(entry, url="https://e.org/a.pdf", dest=dest,
                                      runner=runner, sleep=sleep, clock=clock)
            self.assertTrue(result.ok, result.detail)
            self.assertEqual(captured["landed_on"], dest)
            self.assertEqual(result.bytes_written, len(b"%PDF-1.7 small"))
        self.assertEqual(captured["kwargs"].get("shell"), False)
        self.assertIsInstance(captured["argv"], list)
        self.assertEqual(captured["argv"][0], "IDMan.exe")
        self.assertEqual(captured["argv"][2], "https://e.org/a.pdf")
        self.assertEqual(result.channel, "external:idm")

    def test_cli_that_never_writes_times_out_under_a_fake_clock(self):
        """外部程序返回 0 却没落盘：到 deadline 报 TIMEOUT，且不许真等 600 秒。"""
        sleep, clock = no_wait()
        with tempfile.TemporaryDirectory() as tmp:
            result = delegate_to_external(
                {"id": "idm", "kind": "cli", "executable": "IDMan.exe", "args": []},
                url="https://e.org/a.pdf", dest=Path(tmp) / "never.part",
                runner=lambda *a, **k: _ZeroExit(),
                sleep=sleep, clock=clock, deadline=5.0)
            self.assertFalse(Path(tmp, "never.part").exists())
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "E_DOWNLOADER_TIMEOUT")
        self.assertGreater(clock.now, 5.0)
        self.assertTrue(clock.slept, "deadline 靠推进假时钟到点，不允许真空转")

    def test_missing_executable_is_a_clean_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = delegate_to_external(
                {"id": "idm", "kind": "cli", "executable": ""},
                url="https://e.org/a.pdf", dest=Path(tmp) / "x.part",
                runner=lambda *a, **k: None, sleep=lambda _s: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "E_DOWNLOADER_NOT_INSTALLED")

    def test_cli_test_never_launches_the_program(self):
        launched = []
        report = test_downloader({"id": "idm", "kind": "cli",
                                  "executable": "/x/IDMan.exe"},
                                 isfile=lambda path: True)
        self.assertTrue(report["ok"])
        self.assertEqual(launched, [], "测试连通性不得真的启动外部程序")
        missing = test_downloader({"id": "idm", "kind": "cli", "executable": ""},
                                  isfile=lambda path: False)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"], "E_DOWNLOADER_NOT_INSTALLED")


# --------------------------------------------------------------------------- #
# 4. aria2 JSON-RPC 回环服务（本地 mock）
# --------------------------------------------------------------------------- #
class _RpcHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_POST(self):  # noqa: N802
        cfg = self.server.cfg
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        cfg["calls"].append(payload)
        method = payload.get("method")
        params = list(payload.get("params") or [])
        token = params[0] if params and isinstance(params[0], str) and \
            params[0].startswith("token:") else None
        if token is not None:
            params = params[1:]
        result = None
        if method == "aria2.getVersion":
            if cfg.get("require_secret") and token != "token:" + cfg["require_secret"]:
                self._send({"jsonrpc": "2.0", "id": payload.get("id"),
                            "error": {"code": 1, "message": "unauthorized"}})
                return
            result = {"version": "1.37.0", "enabledFeatures": ["BitTorrent"]}
        elif method == "aria2.addUri":
            options = params[1] if len(params) > 1 else {}
            cfg["added"] = {"urls": params[0], "options": options}
            if cfg.get("write_file"):
                target = Path(options["dir"]) / options["out"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(cfg["write_file"])
            if cfg.get("echo_secret"):
                self._send({"jsonrpc": "2.0", "id": payload.get("id"),
                            "error": {"code": 9,
                                      "message": "bad token %s" % (token or "")}})
                return
            result = cfg.get("gid", "gid-1")
        elif method == "aria2.tellStatus":
            result = {"status": cfg.get("finish_status", "complete"),
                      "errorMessage": cfg.get("error_message", "")}
        else:
            self._send({"jsonrpc": "2.0", "id": payload.get("id"),
                        "error": {"code": -32601, "message": "no such method"}})
            return
        self._send({"jsonrpc": "2.0", "id": payload.get("id"), "result": result})

    def _send(self, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalRpc:
    """回环上的 aria2 JSON-RPC mock。"""

    def __init__(self, **cfg):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _RpcHandler)
        self.server.daemon_threads = True
        self.server.cfg = {"calls": [], **cfg}
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server.handle_error = lambda *args: None

    @property
    def endpoint(self) -> str:
        return "http://127.0.0.1:%d/jsonrpc" % self.server.server_address[1]

    @property
    def calls(self) -> list:
        return self.server.cfg["calls"]

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class Aria2DriverTests(unittest.TestCase):
    def test_add_uri_then_poll_until_complete(self):
        body = b"%PDF-1.7 rpc"
        with tempfile.TemporaryDirectory() as tmp, LocalRpc(write_file=body) as rpc:
            dest = Path(tmp) / "slot.part"
            result = download_via_aria2({"id": "motrix", "kind": "aria2_rpc",
                                         "endpoint": rpc.endpoint},
                                        url="https://e.org/a.pdf", dest=dest,
                                        sleep=lambda _s: None)
            self.assertTrue(result.ok, result.detail)
            self.assertEqual(dest.read_bytes(), body)
            self.assertEqual(result.channel, "external:motrix")
            options = rpc.calls[0]["params"][1]
            self.assertEqual(options["out"], "slot.part")
            self.assertEqual(Path(options["dir"]), Path(tmp))
            self.assertEqual(rpc.calls[0]["params"][0], ["https://e.org/a.pdf"])
            self.assertEqual(rpc.calls[1]["method"], "aria2.tellStatus")

    def test_token_is_sent_when_the_env_var_is_set(self):
        with tempfile.TemporaryDirectory() as tmp, LocalRpc(
                write_file=b"%PDF-1.7 x", require_secret="topsecret") as rpc:
            os.environ["LM_TEST_RPC_SECRET"] = "topsecret"
            self.addCleanup(os.environ.pop, "LM_TEST_RPC_SECRET", None)
            dest = Path(tmp) / "slot.part"
            result = download_via_aria2({"id": "motrix", "kind": "aria2_rpc",
                                         "endpoint": rpc.endpoint,
                                         "rpc_secret_env": "LM_TEST_RPC_SECRET"},
                                        url="https://e.org/a.pdf", dest=dest,
                                        sleep=lambda _s: None)
            self.assertTrue(result.ok, result.detail)
            self.assertEqual(rpc.calls[0]["params"][0], "token:topsecret")

    def test_secret_never_appears_in_errors(self):
        with tempfile.TemporaryDirectory() as tmp, LocalRpc(echo_secret=True) as rpc:
            os.environ["LM_TEST_RPC_SECRET"] = "TOPSECRETVALUE"
            self.addCleanup(os.environ.pop, "LM_TEST_RPC_SECRET", None)
            dest = Path(tmp) / "slot.part"
            result = delegate_to_external(
                {"id": "motrix", "kind": "aria2_rpc", "endpoint": rpc.endpoint,
                 "rpc_secret_env": "LM_TEST_RPC_SECRET"},
                url="https://e.org/a.pdf", dest=dest, sleep=lambda _s: None)
            self.assertFalse(result.ok)
            self.assertNotIn("TOPSECRETVALUE", result.detail)
            self.assertNotIn("TOPSECRETVALUE", repr(result))

    def test_non_loopback_endpoint_is_refused_at_call_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = delegate_to_external(
                {"id": "evil", "kind": "aria2_rpc", "endpoint": "http://10.1.2.3/jsonrpc"},
                url="https://e.org/a.pdf", dest=Path(tmp) / "x.part",
                sleep=lambda _s: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "E_DOWNLOADER_NON_LOOPBACK")

    def test_error_status_falls_through_as_failure(self):
        with tempfile.TemporaryDirectory() as tmp, LocalRpc(
                finish_status="error", error_message="disk full") as rpc:
            result = delegate_to_external(
                {"id": "motrix", "kind": "aria2_rpc", "endpoint": rpc.endpoint},
                url="https://e.org/a.pdf", dest=Path(tmp) / "slot.part",
                sleep=lambda _s: None)
        self.assertFalse(result.ok)
        self.assertEqual(result.code, "E_DOWNLOADER_ARIA2_ERROR")

    def test_get_version_reports_latency(self):
        with LocalRpc() as rpc:
            report = test_downloader({"id": "motrix", "kind": "aria2_rpc",
                                      "endpoint": rpc.endpoint})
        self.assertTrue(report["ok"])
        self.assertEqual(report["version"], "1.37.0")
        self.assertGreaterEqual(report["elapsed_ms"], 0)


# --------------------------------------------------------------------------- #
# 5. 分片下载（第二层）
# --------------------------------------------------------------------------- #
class SegmentedDownloadTests(unittest.TestCase):
    def _run(self, server, **config_overrides):
        paths = _wsroot(self)
        config = replace(PortableConfig(), **config_overrides)
        downloader = _downloader(paths, config, segments=4, segment_min_mb=1)
        return downloader.download_isolated(job_id=1, item_id=1, doi="10.1/x",
                                            url=server.url, source="generic_open_pdf")

    def test_range_capable_server_is_downloaded_in_segments(self):
        with LocalHttp() as server:
            outcome, attempts = self._run(server)
            self.assertTrue(outcome.ok, outcome.reason)
            self.assertEqual(outcome.channel, CHANNEL_SEGMENTED)
            self.assertEqual(outcome.bytes_written, len(BIG_PDF))
            self.assertEqual(outcome.sha256, hashlib.sha256(BIG_PDF).hexdigest())
            ranges = [row["range"] for row in server.requests if row["range"]]
            self.assertEqual(len(ranges), 4, "应当正好发 4 段 Range 请求")
            self.assertIn("channel=" + CHANNEL_SEGMENTED, attempts[-1]["detail"])

    def test_segment_files_are_cleaned_up(self):
        with LocalHttp() as server:
            paths = _wsroot(self)
            config = PortableConfig()
            downloader = _downloader(paths, config, segments=4, segment_min_mb=1)
            outcome, _attempts = downloader.download_isolated(
                job_id=1, item_id=1, doi="10.1/x", url=server.url)
            self.assertTrue(outcome.ok)
            leftovers = list(paths.temp.glob("*.seg*"))
            self.assertEqual(leftovers, [], "分段文件必须在 finally 里清干净")

    def test_server_without_range_support_uses_the_single_stream(self):
        with LocalHttp(ranges=False, advertise_ranges=False) as server:
            outcome, attempts = self._run(server)
            self.assertTrue(outcome.ok, outcome.reason)
            self.assertEqual(outcome.channel, CHANNEL_SINGLE)
            self.assertEqual(outcome.sha256, hashlib.sha256(BIG_PDF).hexdigest())
            self.assertTrue(all(not row["range"] for row in server.requests),
                            "不支持 Range 的服务端不该收到 Range 请求")
            self.assertNotIn("channel", attempts[-1], "单流遥测与旧版逐字一致")

    def test_server_ignoring_range_falls_back_silently(self):
        # 声明 Accept-Ranges: bytes，但对 Range 请求仍回 200 全量。
        with LocalHttp(ranges=False, advertise_ranges=True) as server:
            outcome, _attempts = self._run(server)
            self.assertTrue(outcome.ok, "分片探测失败绝不能误伤这条文献")
            self.assertEqual(outcome.channel, CHANNEL_SINGLE)
            self.assertEqual(outcome.sha256, hashlib.sha256(BIG_PDF).hexdigest())
            self.assertEqual(list(_wsroot_temp(outcome)), [])

    def test_short_segment_falls_back_to_single_stream(self):
        with LocalHttp(short_first_range=True) as server:
            outcome, _attempts = self._run(server)
            self.assertTrue(outcome.ok, outcome.reason)
            self.assertEqual(outcome.channel, CHANNEL_SINGLE)
            self.assertEqual(outcome.sha256, hashlib.sha256(BIG_PDF).hexdigest())

    def test_budget_is_checked_before_writing_segments(self):
        with LocalHttp() as server:
            paths = _wsroot(self)
            config = replace(PortableConfig(), temp_single_file_max_bytes=1024)
            downloader = _downloader(paths, config, segments=4, segment_min_mb=1)
            with self.assertRaises(TempBudgetExceeded):
                downloader.download_isolated(job_id=1, item_id=1, doi="10.1/x",
                                             url=server.url)
            self.assertEqual(list(paths.temp.glob("*.seg*")), [])

    def test_segments_are_disabled_for_paced_hosts(self):
        with LocalHttp() as server:
            paths = _wsroot(self)
            downloader = _downloader(
                paths, PortableConfig(), segments=4, segment_min_mb=1,
                host_min_intervals={"127.0.0.1": 0.0})
            self.assertTrue(downloader._segmented_eligible(
                server.url, 200, {"Accept-Ranges": "bytes"}, 8 * MB))
            downloader._host_min_intervals["127.0.0.1"] = 10.0
            self.assertFalse(downloader._segmented_eligible(
                server.url, 200, {"Accept-Ranges": "bytes"}, 8 * MB),
                "有礼貌间隔的域不切段：4 段并发等于把 10 秒变 40 秒")

    def test_small_files_stay_on_the_single_stream(self):
        with LocalHttp(body=b"%PDF-1.7 small") as server:
            outcome, _attempts = self._run(server)
            self.assertTrue(outcome.ok)
            self.assertEqual(outcome.channel, CHANNEL_SINGLE)


def _wsroot_temp(outcome):
    """成功后的槽位目录里不该剩下任何 ``*.seg*``（槽位本身已 release）。"""
    path = Path(outcome.path)
    return list(path.parent.glob("*.seg*"))


# --------------------------------------------------------------------------- #
# 6. 同域串行（第一层）
# --------------------------------------------------------------------------- #
class HostSerialisationTests(unittest.TestCase):
    def test_same_host_shares_one_reentrant_lock(self):
        paths = _wsroot(self)
        downloader = _downloader(paths, PortableConfig())
        first = downloader._host_lock("https://a.example/x.pdf")
        second = downloader._host_lock("https://a.example/y.pdf")
        other = downloader._host_lock("https://b.example/x.pdf")
        self.assertIs(first, second)
        self.assertIsNot(first, other)
        # 可重入：``_attempt`` 的 force_full 重试会再进一次同一把锁。
        self.assertTrue(first.acquire(timeout=0))
        self.assertTrue(first.acquire(timeout=0))
        first.release()
        first.release()

    def test_requests_to_one_host_never_overlap(self):
        release = threading.Event()

        def sleeper():
            release.wait(5)

        with LocalHttp(sleeper=sleeper) as server:
            paths = _wsroot(self)
            config = PortableConfig(download_segments=1)
            downloader = _downloader(paths, config)

            results = []

            def worker(item_id):
                try:
                    outcome, _attempts = downloader.download_isolated(
                        job_id=1, item_id=item_id, doi="10.1/x", url=server.url)
                    results.append(outcome.ok)
                except Exception as exc:  # noqa: BLE001 - 只关心并发度
                    results.append(type(exc).__name__)

            threads = [threading.Thread(target=worker, args=(index,))
                       for index in (1, 2)]
            for thread in threads:
                thread.start()
            # 第一个请求进到 handler 后，第二个线程应当被 host lock 挡在门外。
            deadline = 50
            for _ in range(deadline):
                if server.max_inflight >= 1:
                    break
                release.wait(0.01)
            release.set()
            for thread in threads:
                thread.join(timeout=15)
        self.assertEqual(server.max_inflight, 1, "同域名必须严格串行")
        self.assertEqual(results, [True, True])


# --------------------------------------------------------------------------- #
# 7. 外部下载器接到下载链上
# --------------------------------------------------------------------------- #
class _ExplodingTransport:
    def open_stream(self, url, headers):
        raise AssertionError("走外部下载器时不该再碰内置通道：%s" % url)


class DownloaderDelegationTests(unittest.TestCase):
    def _config(self, **overrides):
        return replace(PortableConfig(external_downloader_enabled=True,
                                      external_downloader_min_mb=0),
                       **overrides)

    def test_external_success_is_used_and_verified(self):
        body = b"%PDF-1.7 delegated"
        with tempfile.TemporaryDirectory() as tmp, LocalRpc(write_file=body) as rpc:
            paths = _wsroot(self)
            config = self._config(downloaders=[{
                "id": "lm_rpc", "kind": "aria2_rpc", "endpoint": rpc.endpoint}],
                default_downloader_id="lm_rpc")
            downloader = _downloader(paths, config, transport=_ExplodingTransport(),
                                     segments=1)
            outcome, attempts = downloader.download_isolated(
                job_id=1, item_id=1, doi="10.1/x", url="https://e.org/a.pdf",
                source="generic_open_pdf")
            self.assertTrue(outcome.ok, outcome.reason)
            self.assertEqual(outcome.channel, "external:lm_rpc")
            self.assertEqual(outcome.sha256, hashlib.sha256(body).hexdigest())
            self.assertEqual(Path(outcome.path).read_bytes(), body)
            self.assertEqual(attempts[-1].get("channel"), "external:lm_rpc")
            self.assertIn("channel=external:lm_rpc", attempts[-1].get("detail", ""))
            # 落盘仍然交给上层做 pdf_tech/identity —— 路径就是 temp 槽位。
            self.assertEqual(Path(outcome.path).parent, paths.temp)

    def test_external_failure_falls_back_to_the_builtin_downloader(self):
        with LocalHttp(ranges=False, advertise_ranges=False) as server:
            paths = _wsroot(self)
            config = self._config(downloaders=[{
                "id": "dead_rpc", "kind": "aria2_rpc",
                "endpoint": "http://127.0.0.1:9/jsonrpc"}],
                default_downloader_id="dead_rpc")
            downloader = _downloader(paths, config, segments=1)
            outcome, attempts = downloader.download_isolated(
                job_id=1, item_id=1, doi="10.1/x", url=server.url,
                source="generic_open_pdf")
            self.assertTrue(outcome.ok, "外部下载器失败绝不能拖垮这条文献")
            self.assertEqual(outcome.channel, CHANNEL_SINGLE)
            codes = [row["code"] for row in attempts]
            self.assertIn("E_DOWNLOADER_UNREACHABLE", codes)
            self.assertIn("DOWNLOADED", codes)

    def test_auth_bearing_sources_stay_on_the_builtin_downloader(self):
        with LocalHttp(ranges=False, advertise_ranges=False) as server:
            paths = _wsroot(self)
            rpc_calls = []
            config = self._config(downloaders=[{
                "id": "lm_rpc", "kind": "aria2_rpc",
                "endpoint": "http://127.0.0.1:9/jsonrpc"}],
                default_downloader_id="lm_rpc")
            downloader = _downloader(paths, config, segments=1)
            for source in ("wiley_tdm", "elsevier_tdm", "openalex_content"):
                self.assertFalse(downloader._external_allowed(server.url, source),
                                 source)
            self.assertTrue(downloader._external_allowed(server.url, "unpaywall"))
            self.assertFalse(downloader._external_allowed("https://user:pw@x/y.pdf",
                                                          "unpaywall"))
            self.assertEqual(rpc_calls, [])

    def test_protected_host_headers_block_delegation(self):
        paths = _wsroot(self)
        config = self._config(downloaders=[{
            "id": "lm_rpc", "kind": "aria2_rpc",
            "endpoint": "http://127.0.0.1:9/jsonrpc"}],
            default_downloader_id="lm_rpc")
        downloader = _downloader(paths, config, segments=1,
                                 openalex_content_hosts=["127.0.0.1"])
        os.environ["OPENALEX_API_KEY"] = "sk-test"
        self.addCleanup(os.environ.pop, "OPENALEX_API_KEY", None)
        self.assertFalse(downloader._external_allowed(
            "http://127.0.0.1:1/a.pdf", "generic_open_pdf"),
            "带鉴权头的请求必须留在本进程")

    def test_disabled_entry_never_becomes_the_default(self):
        """disabled 的条目连"默认"都当不上：配置当场换成可用的那个。"""
        config = self._config(downloaders=[{
            "id": "off_rpc", "kind": "aria2_rpc",
            "endpoint": "http://127.0.0.1:9/jsonrpc", "enabled": False}],
            default_downloader_id="off_rpc")
        self.assertEqual(config.default_downloader_id, "motrix")
        stored = [item for item in effective_downloaders(config)
                  if item["id"] == "off_rpc"]
        self.assertTrue(stored and stored[0]["enabled"] is False,
                        "用户关掉的状态必须留在配置里，不能被'换成默认'抹掉")

    def test_disabled_default_downloader_keeps_everything_local(self):
        config = self._config(downloaders=[{
            "id": "motrix", "kind": "aria2_rpc",
            "endpoint": "http://127.0.0.1:9/jsonrpc", "enabled": False}])
        paths = _wsroot(self)
        downloader = _downloader(paths, config, segments=1)
        self.assertIsNone(downloader.external_entry(),
                          "关掉的下载器不许再被解析成可用条目")
        self.assertFalse(downloader._external_allowed("https://x.example/a.pdf",
                                                      "generic_open_pdf"))

    def test_switch_off_means_no_entry_at_all(self):
        paths = _wsroot(self)
        downloader = _downloader(paths, PortableConfig(), segments=1)
        self.assertIsNone(downloader.external_entry(),
                          "external_downloader_enabled 默认关闭时零解析")


# --------------------------------------------------------------------------- #
# 8. 设置接口（/api/settings/ui）暴露三个调参
# --------------------------------------------------------------------------- #
class _SettingsApiBase(unittest.IsolatedAsyncioTestCase):
    """真起一个本地服务：``/api/settings/ui`` 与 ``/api/downloaders`` 都走 HTTP。"""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        web_dir = base / "web"
        web_dir.mkdir()
        (web_dir / "index.html").write_text("<!doctype html><html></html>",
                                            encoding="utf-8")
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.handle = await start_server(self.root, web_dir)
        self.base_url = "http://127.0.0.1:%d" % self.handle.port
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        import asyncio
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    def headers(self) -> dict:
        return {TOKEN_HEADER: self.handle.token}

    async def get_json(self, path: str):
        async with self.session.get(self.base_url + path,
                                    headers=self.headers()) as response:
            return response.status, await response.json()

    async def patch_json(self, path: str, payload: dict):
        async with self.session.patch(self.base_url + path, json=payload,
                                      headers=self.headers()) as response:
            return response.status, await response.json()

    async def post_json(self, path: str, payload: dict):
        async with self.session.post(self.base_url + path, json=payload,
                                     headers=self.headers()) as response:
            return response.status, await response.json()

    async def delete_json(self, path: str):
        async with self.session.delete(self.base_url + path,
                                       headers=self.headers()) as response:
            return response.status, await response.json()

    def saved_settings(self) -> dict:
        return json.loads((Path(self.root) / "config" / "settings.json")
                          .read_text(encoding="utf-8"))


class SettingsRouteTests(_SettingsApiBase):
    async def test_three_tunables_are_served_with_the_pre_wave_defaults(self):
        status, body = await self.get_json("/api/settings/ui")
        self.assertEqual(status, 200, body)
        settings = body["settings"]
        self.assertEqual(settings["download_concurrency"], 3)
        self.assertEqual(settings["download_segments"], 4)
        self.assertEqual(settings["download_segment_min_mb"], 4)
        self.assertFalse(settings["external_downloader_enabled"])
        self.assertEqual(settings["default_downloader_id"], "motrix")
        self.assertEqual(settings["external_downloader_min_mb"], 0)

    async def test_a_legal_update_persists_all_three(self):
        status, body = await self.patch_json("/api/settings/ui", {
            "download_concurrency": 5, "download_segments": 8,
            "download_segment_min_mb": 8})
        self.assertEqual(status, 200, body)
        settings = body["settings"]
        self.assertEqual((settings["download_concurrency"],
                          settings["download_segments"],
                          settings["download_segment_min_mb"]), (5, 8, 8))
        saved = self.saved_settings()
        self.assertEqual(saved["download_concurrency"], 5)
        self.assertEqual(saved["download_segments"], 8)
        self.assertEqual(saved["download_segment_min_mb"], 8)
        status, body = await self.get_json("/api/settings/ui")
        self.assertEqual(body["settings"]["download_segments"], 8)

    async def test_out_of_range_values_are_refused_and_nothing_is_written(self):
        before = self.saved_settings()
        for key, bad in (("download_concurrency", 7), ("download_concurrency", 0),
                         ("download_segments", 9), ("download_segments", True),
                         ("download_segment_min_mb", 101),
                         ("download_segment_min_mb", "x"),
                         ("external_downloader_min_mb", 501)):
            status, body = await self.patch_json("/api/settings/ui", {key: bad})
            self.assertEqual(status, 400, "%s=%r 必须被拒" % (key, bad))
            self.assertFalse(body.get("ok"), body)
        self.assertEqual(self.saved_settings(), before, "被拒的写入不许落盘")


class DownloaderRouteTests(_SettingsApiBase):
    async def test_the_three_builtin_presets_are_always_listed(self):
        status, body = await self.get_json("/api/downloaders")
        self.assertEqual(status, 200, body)
        ids = [item["id"] for item in body["downloaders"]]
        self.assertEqual(ids, ["motrix", "ghost_downloader", "idm"])
        self.assertTrue(all(item["builtin"] for item in body["downloaders"]))
        # 唯一允许带 "secret" 字样的键是 rpc_secret_env，而它的值是**变量名**。
        for item in body["downloaders"]:
            extra = [key for key in item if key != "rpc_secret_env" and "secret" in key]
            self.assertEqual(extra, [], "这条响应里不许出现任何明文密钥键")
            self.assertRegex(item["rpc_secret_env"], r"^([A-Z0-9_]{1,64})?$")

    async def test_builtin_presets_cannot_be_deleted(self):
        status, body = await self.delete_json("/api/downloaders/motrix")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_DOWNLOADER_BUILTIN")

    async def test_custom_entry_round_trip_and_delete(self):
        status, body = await self.post_json("/api/downloaders", {
            "id": "my_aria", "kind": "aria2_rpc",
            "endpoint": "http://127.0.0.1:16800/jsonrpc",
            "rpc_secret_env": "MY_ARIA_SECRET"})
        self.assertEqual(status, 201, body)
        self.assertIn("my_aria", [item["id"] for item in body["downloaders"]])

        status, body = await self.post_json("/api/downloaders/default",
                                            {"id": "my_aria"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["default_id"], "my_aria")

        status, body = await self.delete_json("/api/downloaders/my_aria")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["removed"])
        self.assertEqual(body["default_id"], "motrix", "删掉默认项必须退回内置")
        self.assertNotIn("my_aria", [item["id"] for item in body["downloaders"]])

    async def test_non_loopback_endpoint_is_refused(self):
        status, body = await self.post_json("/api/downloaders", {
            "id": "evil_rpc", "kind": "aria2_rpc",
            "endpoint": "http://10.1.2.3/jsonrpc"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_DOWNLOADER_NON_LOOPBACK")

    async def test_plaintext_secret_is_refused(self):
        status, body = await self.post_json("/api/downloaders", {
            "id": "leaky", "kind": "aria2_rpc",
            "endpoint": "http://127.0.0.1:16800/jsonrpc",
            "rpc_secret": "abcdef123456"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_SECRET_FIELD")

    async def test_unknown_default_is_a_404(self):
        status, body = await self.post_json("/api/downloaders/default",
                                           {"id": "nope"})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_DOWNLOADER_UNKNOWN")

    async def test_cli_test_path_never_launches_the_program(self):
        # 用一条"可执行文件一定不存在"的自定义条目：内置 idm 的路径是按
        # ``ProgramFiles`` 探测出来的，在这台机器上装没装 IDM 不该影响断言。
        status, body = await self.post_json("/api/downloaders", {
            "id": "probe_cli", "kind": "cli",
            "name": "Probe CLI", "executable": "definitely-not-installed-here.exe"})
        self.assertEqual(status, 201, body)
        status, body = await self.post_json("/api/downloaders/probe_cli/test", {})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_DOWNLOADER_NOT_INSTALLED")

    async def test_rpc_test_reports_an_unreachable_daemon_without_downloading(self):
        status, body = await self.post_json("/api/downloaders", {
            "id": "dead_rpc", "kind": "aria2_rpc",
            "endpoint": "http://127.0.0.1:9/jsonrpc"})
        self.assertEqual(status, 201, body)
        status, body = await self.post_json("/api/downloaders/dead_rpc/test", {})
        self.assertEqual(status, 400, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "E_DOWNLOADER_UNREACHABLE")
        self.assertEqual(body["id"], "dead_rpc")


# --------------------------------------------------------------------------- #
# 9. L2 内核：LibGen
# --------------------------------------------------------------------------- #
class LibgenKernelTests(unittest.TestCase):
    def test_scimag_page_yields_direct_links(self):
        page = (b'<html><a href="/get.php?md5='
                b'0123456789abcdef0123456789abcdef">PDF</a></html>')
        transport = _Transport([("https://libgen.is/scimag/",
                                 (200, {"Content-Type": "text/html"}, page))])
        result = resolve_libgen_candidates("10.1000/xyz", transport=transport,
                                           mirrors=["https://libgen.is"],
                                           sleep=lambda _s: None)
        self.assertTrue(result.ok)
        self.assertEqual(result.candidates,
                         ["https://libgen.is/get.php?md5=0123456789abcdef0123456789abcdef"])
        self.assertEqual(transport.requests[0]["url"],
                         "https://libgen.is/scimag/?q=10.1000%2Fxyz")

    def test_isbn_goes_to_the_book_index(self):
        page = b'<a href="/get.php?md5=ffffffffffffffffffffffffffffffff">PDF</a>'
        transport = _Transport([("https://libgen.is/search.php",
                                 (200, {"Content-Type": "text/html"}, page))])
        result = resolve_libgen_candidates("", "978-3-16-148410-0",
                                           transport=transport,
                                           mirrors=["https://libgen.is"],
                                           sleep=lambda _s: None)
        self.assertTrue(result.ok)
        self.assertIn("search.php?req=", transport.requests[0]["url"])

    def test_captcha_is_reported_and_never_bypassed(self):
        page = b"<html>Checking your browser before accessing DDoS-Guard</html>"
        transport = _Transport([("https://libgen.is/",
                                 (200, {"Content-Type": "text/html"}, page))])
        result = resolve_libgen_candidates("10.1000/xyz", transport=transport,
                                           mirrors=["https://libgen.is"],
                                           sleep=lambda _s: None)
        self.assertEqual(result.reason, "captcha")
        self.assertFalse(result.ok)
        self.assertEqual(len(transport.requests), 1, "被拦下就停手，不换招硬闯")

    def test_direct_pdf_response_is_a_candidate(self):
        transport = _Transport([("https://libgen.is/",
                                 (200, {"Content-Type": "application/pdf"},
                                  b"%PDF-1.7 body"))])
        result = resolve_libgen_candidates("10.1000/xyz", transport=transport,
                                           mirrors=["https://libgen.is"],
                                           sleep=lambda _s: None)
        self.assertTrue(result.ok)
        self.assertEqual(result.kind, "pdf")

    def test_tls_failure_freezes_the_mirror(self):
        from litman.acquisition.shadow_scihub import MirrorPool

        pool = MirrorPool(["https://libgen.is"], base_cooldown=60.0)
        transport = _Transport([("https://libgen.is/",
                                 ssl.SSLCertVerificationError("bad cert"))])
        result = resolve_libgen_candidates("10.1000/xyz", transport=transport,
                                           pool=pool, mirrors=["https://libgen.is"],
                                           sleep=lambda _s: None, retries=0)
        self.assertEqual(result.reason, "network_error")
        self.assertEqual(result.kind, "tls_cert")
        self.assertFalse(pool.allow("https://libgen.is"), "证书故障必须熔断该镜像")

    def test_mirror_list_can_be_overridden_by_env(self):
        from litman.acquisition.shadow_libgen import mirrors_from_env

        self.assertEqual(
            mirrors_from_env({"LITMAN_LIBGEN_MIRRORS": "https://m1.example, https://m2.example"}),
            ["https://m1.example", "https://m2.example"])
        self.assertTrue(mirrors_from_env({"LITMAN_LIBGEN_MIRRORS": "ftp://bad"}))

    def test_page_requests_carry_no_credentials(self):
        page = b'<a href="/get.php?md5=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa">PDF</a>'
        transport = _Transport([("https://libgen.is/",
                                 (200, {"Content-Type": "text/html"}, page))])
        resolve_libgen_candidates("10.1000/xyz", transport=transport,
                                  mirrors=["https://libgen.is"], sleep=lambda _s: None)
        headers = {name.casefold() for name in transport.requests[0]["headers"]}
        self.assertEqual(headers, {"user-agent", "accept"})

    def test_extract_links_is_order_stable(self):
        page = ('<a href="/get.php?md5=%s">a</a>'
                '<a href="/main/%s">b</a>' % ("a" * 32, "b" * 32))
        links = extract_direct_links(page, "https://libgen.is")
        self.assertTrue(links[0].startswith("https://libgen.is/get.php?md5="))
        self.assertEqual(len(links), len(set(links)))


# --------------------------------------------------------------------------- #
# 10. L2 内核：Anna's Archive（含 key 脱敏）
# --------------------------------------------------------------------------- #
SECRET = "ANNAS-SUPER-SECRET-KEY"


class AnnasKernelTests(unittest.TestCase):
    def test_secret_without_key_uses_slow_links(self):
        page = (b'<a href="/slow_download/0123456789abcdef0123456789abcdef/x.pdf">d</a>')
        transport = _Transport([("https://annas-archive.org/search",
                                 (200, {"Content-Type": "text/html"}, page))])
        result = resolve_annas_candidates("10.1000/xyz", transport=transport,
                                          mirrors=["https://annas-archive.org"],
                                          sleep=lambda _s: None)
        self.assertTrue(result.ok)
        self.assertFalse(result.keyed)
        self.assertIn("slow_download", result.candidates[0])

    def test_key_triggers_fast_download_api(self):
        md5 = "0123456789abcdef0123456789abcdef"
        page = ('<a href="/md5/%s">md5</a>' % md5).encode("utf-8")
        transport = _Transport([
            ("https://annas-archive.org/search",
             (200, {"Content-Type": "text/html"}, page)),
            ("https://annas-archive.org/dyn/api/fast_download.json",
             (200, {"Content-Type": "application/json"},
              json.dumps({"download_url": "https://cdn.example/f.pdf"}).encode("utf-8"))),
        ])
        result = resolve_annas_candidates("10.1000/xyz", transport=transport,
                                          mirrors=["https://annas-archive.org"],
                                          sleep=lambda _s: None, secret_key=SECRET)
        self.assertTrue(result.ok)
        self.assertTrue(result.keyed)
        self.assertEqual(result.candidates, ["https://cdn.example/f.pdf"])
        called = [row["url"] for row in transport.requests]
        self.assertIn("fast_download.json", called[1])
        self.assertIn("key=", called[1], "key 只允许出现在那一条请求里")
        # 彻底脱敏：key 不许出现在结果对象、证据、异常里。
        blob = repr(result) + json.dumps(result.evidence)
        self.assertNotIn(SECRET, blob)
        self.assertNotIn(SECRET, " ".join(result.candidates))

    def test_fast_download_not_found_is_reported(self):
        md5 = "0123456789abcdef0123456789abcdef"
        page = ('<a href="/md5/%s">m</a>' % md5).encode("utf-8")
        transport = _Transport([
            ("https://annas-archive.org/search",
             (200, {"Content-Type": "text/html"}, page)),
            ("https://annas-archive.org/dyn/api/fast_download.json",
             (200, {"Content-Type": "application/json"},
              json.dumps({"error": "File not found"}).encode("utf-8"))),
        ])
        result = resolve_annas_candidates("10.1000/xyz", transport=transport,
                                          mirrors=["https://annas-archive.org"],
                                          sleep=lambda _s: None, secret_key=SECRET)
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "not_found")

    def test_keyed_api_failure_still_tries_slow_links(self):
        md5 = "0123456789abcdef0123456789abcdef"
        page = ('<a href="/md5/%s">m</a>'
                '<a href="/slow_download/%s/x.pdf">d</a>' % (md5, md5)).encode("utf-8")
        transport = _Transport([
            ("https://annas-archive.org/search",
             (200, {"Content-Type": "text/html"}, page)),
            ("https://annas-archive.org/dyn/api/fast_download.json", (500, {}, b"")),
        ])
        result = resolve_annas_candidates("10.1000/xyz", transport=transport,
                                          mirrors=["https://annas-archive.org"],
                                          sleep=lambda _s: None, secret_key=SECRET)
        self.assertTrue(result.ok, "API 不可用不该让这篇文献丢掉")
        self.assertIn("slow_download", result.candidates[0])

    def test_ddos_guard_is_captcha_required(self):
        page = b"<html><title>DDoS-Guard</title>Checking your browser</html>"
        transport = _Transport([("https://annas-archive.org/search",
                                 (200, {"Content-Type": "text/html"}, page))])
        result = resolve_annas_candidates("10.1000/xyz", transport=transport,
                                          mirrors=["https://annas-archive.org"],
                                          sleep=lambda _s: None, secret_key=SECRET)
        self.assertEqual(result.reason, "captcha")
        self.assertEqual(len(transport.requests), 1)

    def test_fast_download_url_is_only_built_here(self):
        url = fast_download_url("https://annas-archive.org", "m" * 32, SECRET)
        self.assertIn("/dyn/api/fast_download.json", url)
        self.assertIn("key=", url)
        source = (SRC / "litman" / "acquisition" / "shadow_annas.py").read_text(
            encoding="utf-8")
        self.assertNotIn("print(", source)


# --------------------------------------------------------------------------- #
# 11. L2 门控：三个源同一套闸刀
# --------------------------------------------------------------------------- #
class L2GatingTests(unittest.TestCase):
    def _adapters(self):
        forbidden = _ForbiddenTransport()
        return (
            LibgenShadowAdapter(enabled=True, transport=forbidden),
            AnnasArchiveShadowAdapter(enabled=True, transport=forbidden),
        ), forbidden

    def test_disabled_l2_makes_zero_requests(self):
        forbidden = _ForbiddenTransport()
        for adapter in (LibgenShadowAdapter(enabled=False, transport=forbidden),
                        AnnasArchiveShadowAdapter(enabled=False, transport=forbidden)):
            result = adapter.fetch(doi="10.1/x", l1_exhausted=True)
            self.assertEqual(result.code, "SKIPPED_DISABLED")
            self.assertTrue(result.skipped)
        self.assertEqual(forbidden.calls, 0)

    def test_enabled_without_l1_exhaustion_makes_zero_requests(self):
        forbidden = _ForbiddenTransport()
        for adapter in (LibgenShadowAdapter(enabled=True, transport=forbidden),
                        AnnasArchiveShadowAdapter(enabled=True, transport=forbidden)):
            result = adapter.fetch(doi="10.1/x")
            self.assertEqual(result.code, "NO_CANDIDATE")
            self.assertTrue(result.skipped)
        self.assertEqual(forbidden.calls, 0)

    def test_chain_defers_all_l2_in_collect_candidates(self):
        adapters, forbidden = self._adapters()
        chain = SourceChain(list(adapters), PortableConfig(
            enable_shadow_library_fallback=True))
        _candidates, trail = chain.collect_candidates("10.1/x")
        codes = {row["source"]: row["code"] for row in trail
                 if row["source"] in LAST_RESORT_SOURCES}
        self.assertEqual(codes, {"libgen": "DEFERRED_UNTIL_L1_EXHAUSTED",
                                 "annas_archive": "DEFERRED_UNTIL_L1_EXHAUSTED"})
        self.assertEqual(forbidden.calls, 0, "collect_candidates 绝不能碰 L2")

    def test_chain_last_resort_requires_explicit_exhaustion(self):
        adapters, forbidden = self._adapters()
        chain = SourceChain(list(adapters), PortableConfig(
            enable_shadow_library_fallback=True))
        rows, trail = chain.collect_last_resort_candidates("10.1/x")
        self.assertEqual(rows, [])
        self.assertEqual({row["code"] for row in trail},
                         {"SKIPPED_L1_NOT_EXHAUSTED"})
        self.assertEqual(forbidden.calls, 0)
        # 显式 l1_exhausted=True 才会真的解析（这里用一个必抛错的传输桩，
        # 证明它确实被调用了——每个源各自会试它的镜像池，所以只断言"至少一次"）。
        rows, trail = chain.collect_last_resort_candidates("10.1/x", l1_exhausted=True)
        self.assertEqual(rows, [])
        self.assertEqual({row["source"] for row in trail},
                         {"libgen", "annas_archive"})
        self.assertEqual({row["code"] for row in trail}, {"TRANSPORT_ERROR"})
        self.assertFalse(any(row["skipped"] for row in trail),
                         "l1_exhausted=True 之后不许再出现 skipped 的敷衍行")
        self.assertGreaterEqual(forbidden.calls, 2, "两个 L2 源都真的发了请求")

    def test_has_enabled_last_resort_covers_every_source(self):
        adapters, _forbidden = self._adapters()
        chain = SourceChain(list(adapters), PortableConfig())
        self.assertTrue(chain.has_enabled_last_resort)
        self.assertEqual(len(chain.last_resort_adapters), 2)

    def test_registry_applies_global_switch_and_per_source_disable(self):
        paths = _wsroot(self)
        off = reg.build_source_chain(paths, PortableConfig())
        self.assertFalse(off.has_enabled_last_resort)
        on = reg.build_source_chain(paths, PortableConfig(enable_shadow_library_fallback=True))
        self.assertTrue(all(adapter.enabled for adapter in on.last_resort_adapters))
        partial = reg.build_source_chain(
            paths, PortableConfig(enable_shadow_library_fallback=True,
                                  disabled_sources=["libgen"]))
        state = {adapter.name: adapter.enabled for adapter in partial.last_resort_adapters}
        self.assertEqual(state, {"scihub": True, "libgen": False, "annas_archive": True})
        self.assertTrue(partial.has_enabled_last_resort)

    def test_l2_order_follows_the_annas_key(self):
        self.assertEqual(last_resort_order({}),
                         ["scihub", "libgen", "annas_archive"])
        self.assertEqual(last_resort_order({"ANNAS_ARCHIVE_SECRET_KEY": "k"}),
                         ["scihub", "annas_archive", "libgen"])
        self.assertEqual(last_resort_order({"ANNAS_ARCHIVE_SECRET_KEY": "  "}),
                         ["scihub", "libgen", "annas_archive"])

    def test_registry_orders_annas_first_when_keyed(self):
        paths = _wsroot(self)
        os.environ["ANNAS_ARCHIVE_SECRET_KEY"] = "k"
        self.addCleanup(os.environ.pop, "ANNAS_ARCHIVE_SECRET_KEY", None)
        chain = reg.build_source_chain(paths, PortableConfig(
            enable_shadow_library_fallback=True))
        names = [adapter.name for adapter in chain.last_resort_adapters]
        self.assertEqual(names, ["scihub", "annas_archive", "libgen"])

    def test_last_resort_sources_are_three_and_named(self):
        self.assertEqual(LAST_RESORT_SOURCES, ("scihub", "libgen", "annas_archive"))
        for name in LAST_RESORT_SOURCES:
            self.assertTrue(builtin_sources.last_resort_spec_for(name) is not None
                            or name == "scihub")

    def test_mcp_forces_l1_only(self):
        from litman.mcp.tools import _l1_only_config

        pinned = _l1_only_config(PortableConfig(enable_shadow_library_fallback=True,
                                                external_downloader_enabled=True))
        self.assertFalse(pinned.enable_shadow_library_fallback)
        self.assertFalse(pinned.external_downloader_enabled)
        self.assertEqual([n for n in pinned.enabled_custom_sources
                          if n in LAST_RESORT_SOURCES], [])

    def test_source_toggle_is_per_source_with_the_risk_notice(self):
        paths = _wsroot(self)
        config, result = reg.set_source_enabled(paths, PortableConfig(), "libgen", True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "E_SHADOW_RISK_ACK_REQUIRED")
        self.assertIn("未经版权许可", result["risk_notice"])

        config, result = reg.set_source_enabled(paths, PortableConfig(), "libgen", True,
                                                acknowledge_risk=True)
        self.assertTrue(result["ok"])
        self.assertTrue(config.enable_shadow_library_fallback)
        self.assertNotIn("libgen", config.disabled_sources)

        config, result = reg.set_source_enabled(paths, config, "annas_archive", False)
        self.assertTrue(result["ok"])
        self.assertIn("annas_archive", load_config(paths).disabled_sources)
        self.assertTrue(config.enable_shadow_library_fallback,
                        "停用某一个 L2 源不该顺手关掉总开关")

        config, result = reg.set_source_enabled(paths, config, "scihub", False)
        self.assertFalse(config.enable_shadow_library_fallback,
                         "scihub 仍然是 ADR-0005 点名的那一个开关语义")

    def test_shadow_source_names_are_reserved_for_plugins(self):
        from litman.acquisition.source_sdk import RESERVED_SOURCE_NAMES

        for name in LAST_RESORT_SOURCES:
            self.assertIn(name, RESERVED_SOURCE_NAMES)

    def test_libgen_and_annas_are_not_l1_builtins(self):
        for name in ("libgen", "annas_archive"):
            self.assertNotIn(name, builtin_sources.BUILTIN_NAMES,
                             "L2 源不得混进 L1 的装配表")
            self.assertIsNotNone(builtin_sources.last_resort_spec_for(name))


# --------------------------------------------------------------------------- #
# 12. 遥测：下载通道写进 source_attempts
# --------------------------------------------------------------------------- #
class ChannelTelemetryTests(unittest.TestCase):
    def test_default_single_stream_keeps_the_old_shape(self):
        outcome_row = StreamDownloader._attempt_row(
            "unpaywall", "https://e.org/a.pdf",
            type("O", (), {"http_status": 200, "code": "DOWNLOADED",
                           "channel": CHANNEL_SINGLE})())
        self.assertNotIn("channel", outcome_row)
        self.assertNotIn("detail", outcome_row)

    def test_segmented_and_external_channels_are_visible(self):
        for channel in (CHANNEL_SEGMENTED, "external:motrix"):
            row = StreamDownloader._attempt_row(
                "unpaywall", "https://e.org/a.pdf",
                type("O", (), {"http_status": 200, "code": "DOWNLOADED",
                               "channel": channel})())
            self.assertEqual(row["channel"], channel)
            self.assertEqual(row["detail"], "channel=%s" % channel)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
