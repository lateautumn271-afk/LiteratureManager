"""V2.9-T1：机构 TDM（Wiley TDM + Elsevier ScienceDirect）与域隔离鉴权。

六组覆盖：

1. 两个适配器的环境变量别名、无 Key 静默跳过、DOI 前缀门控、URL 形态（Wiley 的
   ``/`` 必须编码成 ``%2F``）与"URL 零凭证"；
2. ``source_registry`` 的别名感知（``ELSEVIER_KEY`` / ``TDM_API_TOKEN`` 也要算
   "已配置"）、``candidate_priority`` 的 TDM 档位；
3. Wiley 302 **跨端口**重定向：端口 A 收到 Token，端口 B（外部存储域）**收不到**；
4. Elsevier 端到端：精确 ``Accept`` + 双凭证头、XML 合同的 ``HTML_NOT_PDF``、
   ``401/403/406/429`` 映射；
5. 按域礼貌限速：3 线程并发时被节流；
6. ``peek_text`` 不带机构头、落地页展开对两个 API 域止损。

全部离线：HTTP 只连测试自己起的 ``127.0.0.1`` 服务，凭证由测试临时注入。
"""

import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman.acquisition import source_registry as reg  # noqa: E402
from litman.acquisition.builtin_sources import (  # noqa: E402
    elsevier_tdm,
    wiley_tdm,
)
from litman.acquisition.downloader import (  # noqa: E402
    HTML_CONTENT_TYPES,
    NON_PDF_CONTENT_TYPES,
    StreamDownloader,
)
from litman.acquisition.sources import (  # noqa: E402
    Candidate,
    candidate_priority,
    sanitize_url,
)
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.pipeline import orchestrator  # noqa: E402
from litman.portable import PortableConfig, init_portable_root  # noqa: E402

WILEY_TOKEN = "wiley-secret-token-abc123"
ELSEVIER_KEY = "elsevier-secret-key-xyz789"
ELSEVIER_INST = "elsevier-inst-token-777"
PDF_STUB = b"%PDF-1.7\n" + (b"payload-" * 200) + b"\n%%EOF\n"
XML_STUB = b"<?xml version='1.0'?><article><ce:title/></article>"

# 这些键在测试里必须完全可控：残留的机器环境变量会让"无 Key"用例假失败。
_CRED_KEYS = {
    "WILEY_TDM_TOKEN", "WILEY_TDM_CLIENT_TOKEN", "TDM_API_TOKEN",
    "ELSEVIER_API_KEY", "ELSEVIER_KEY", "ELSEVIER_INSTTOKEN", "ELSEVIER_INST_TOKEN",
    "ELSEVIER_PDF_OPT_IN", "OPENALEX_API_KEY",
}


@contextmanager
def _env(**overrides):
    """剔除全部凭证类变量后注入指定值；其余环境原样保留。"""
    base = {k: v for k, v in os.environ.items() if k not in _CRED_KEYS}
    base.update(overrides)
    with mock.patch.dict(os.environ, base, clear=True):
        yield


class _NoDb:
    """任何属性访问都视为"碰了 DB"，直接炸掉（download_isolated 必须零 DB）。"""

    def __getattr__(self, name):
        raise AssertionError("download_isolated 不得触碰 db（访问了 %s）" % name)


# --------------------------------------------------------------------------- #
# 本地 mock server：记录收到的请求头，可返回 PDF / XML / 状态码 / 302
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_GET(self):                       # noqa: N802 - http.server 约定
        cfg = self.server.cfg
        with cfg["lock"]:
            cfg["requests"].append({"path": self.path, "headers": dict(self.headers)})
        route = cfg["routes"].get(self.path) or cfg["routes"].get("*") or ("status", 404)
        kind = route[0]
        if kind == "redirect":
            self.send_response(route[2] if len(route) > 2 else 302)
            self.send_header("Location", route[1])
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if kind == "status":
            self.send_response(int(route[1]))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body, content_type = route[1], route[2]
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class _Server:
    def __init__(self, routes):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.cfg = {"routes": dict(routes), "requests": [], "lock": threading.Lock()}
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.httpd.server_address[1]

    @property
    def requests(self):
        return self.httpd.cfg["requests"]

    def headers_for(self, path):
        for row in self.requests:
            if row["path"] == path:
                return {k.casefold(): v for k, v in row["headers"].items()}
        return {}

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _all_files(root) -> list:
    return [path for path in Path(root).rglob("*") if path.is_file()]


# --------------------------------------------------------------------------- #
# 1. 适配器：环境别名 / 前缀门控 / URL 形态
# --------------------------------------------------------------------------- #
class _Ctx:
    """最小 SourceContext 替身：只提供 ``transport`` 与白名单 ``env``。"""

    def __init__(self, env=None):
        self.transport = None
        self._env = dict(env or {})

    def env(self, name, default=""):
        return self._env.get(name, default)


class WileyAdapterTests(unittest.TestCase):
    def test_official_window_interval_is_ten_seconds(self):
        """Wiley 个人 Token 是「60 次/10 分钟」的持续窗口；10s/篇 = 6 篇/分。"""
        from litman.acquisition import downloader as dl
        self.assertEqual(dl.WILEY_TDM_MIN_INTERVAL, 10.0)
        self.assertEqual(dl.ELSEVIER_TDM_MIN_INTERVAL, 0.25)
        # 默认构造器必须真的用上这个间隔，且仍允许覆盖。
        workspace = TempWorkspace(init_portable_root(
            Path(tempfile.mkdtemp()) / "p"), PortableConfig())
        default = StreamDownloader(workspace, _NoDb(), PortableConfig(),
                                   sleep=lambda _s: None)
        self.addCleanup(default._keepalive.close)
        self.assertEqual(default._host_min_intervals["api.wiley.com"], 10.0)
        overridden = StreamDownloader(workspace, _NoDb(), PortableConfig(),
                                      sleep=lambda _s: None,
                                      wiley_tdm_hosts=("127.0.0.1",),
                                      host_min_intervals={"127.0.0.1": 0.01})
        self.addCleanup(overridden._keepalive.close)
        self.assertEqual(overridden._host_min_intervals["127.0.0.1"], 0.01)

    def test_token_aliases_follow_documented_priority(self):
        self.assertEqual(wiley_tdm.tdm_token({
            "WILEY_TDM_TOKEN": "a", "WILEY_TDM_CLIENT_TOKEN": "b",
            "TDM_API_TOKEN": "c"}), "a")
        self.assertEqual(wiley_tdm.tdm_token({
            "WILEY_TDM_CLIENT_TOKEN": "b", "TDM_API_TOKEN": "c"}), "b")
        self.assertEqual(wiley_tdm.tdm_token({"TDM_API_TOKEN": "c"}), "c")
        self.assertEqual(wiley_tdm.tdm_token({}), "")

    def test_missing_env_is_satisfied_by_any_alias(self):
        self.assertEqual(wiley_tdm.missing_required_env({"WILEY_TDM_TOKEN": "a"}), [])
        self.assertEqual(wiley_tdm.missing_required_env({"WILEY_TDM_CLIENT_TOKEN": "b"}), [])
        self.assertEqual(wiley_tdm.missing_required_env({"TDM_API_TOKEN": "c"}), [])
        self.assertEqual(wiley_tdm.missing_required_env({}), ["WILEY_TDM_TOKEN"])

    def test_no_token_means_disabled_and_zero_network(self):
        adapter = wiley_tdm.WileyTDMAdapter(None, token="")
        self.assertFalse(adapter.enabled)
        result = adapter.fetch(doi="10.1002/advs.202001234")
        self.assertTrue(result.skipped)
        self.assertEqual(result.code, "SKIPPED_NO_KEY")
        self.assertEqual(result.candidates, [])

    def test_prefix_gate_blocks_foreign_dois(self):
        adapter = wiley_tdm.WileyTDMAdapter(None, token=WILEY_TOKEN)
        self.assertTrue(adapter.enabled)
        blocked = adapter.fetch(doi="10.1016/j.cell.2020.01.001")
        self.assertEqual(blocked.code, "NO_OA_CANDIDATE")
        self.assertEqual(blocked.candidates, [])

    def test_candidate_url_encodes_slash_and_carries_no_credential(self):
        adapter = wiley_tdm.WileyTDMAdapter(None, token=WILEY_TOKEN)
        result = adapter.fetch(doi="10.1002/ADVS.202001234")
        self.assertEqual(result.code, "CANDIDATES")
        candidate = result.candidates[0]
        self.assertEqual(candidate.source, "wiley_tdm")
        self.assertEqual(candidate.note, "wiley_tdm_pdf")
        self.assertIn("/articles/10.1002%2FADVS.202001234", candidate.url)
        # DOI 整体是**单个**路径段：编码后不得再有裸斜杠或二级路径。
        tail = candidate.url.split("/articles/", 1)[1]
        self.assertNotIn("/", tail)
        self.assertNotIn(WILEY_TOKEN, candidate.url)
        self.assertEqual(candidate.url, candidate.url.replace(WILEY_TOKEN, ""))

    def test_create_source_reads_only_whitelisted_aliases(self):
        with _env(TDM_API_TOKEN=WILEY_TOKEN):
            adapter = wiley_tdm.create_source(_Ctx({"TDM_API_TOKEN": WILEY_TOKEN}))
        self.assertTrue(adapter.enabled)
        with _env():
            self.assertFalse(wiley_tdm.create_source(_Ctx({})).enabled)


class ElsevierAdapterTests(unittest.TestCase):
    def test_key_aliases_include_legacy_elsevier_key(self):
        self.assertEqual(elsevier_tdm.api_key({"ELSEVIER_API_KEY": "k1"}), "k1")
        self.assertEqual(elsevier_tdm.api_key({"ELSEVIER_KEY": "k2"}), "k2")
        self.assertEqual(elsevier_tdm.api_key({}), "")

    def test_missing_env_reports_insttoken_when_only_personal_key(self):
        # V2.9.1：只有个人 Key 时"缺 Insttoken"——否则 sources list 会撒谎说就绪。
        self.assertEqual(elsevier_tdm.missing_required_env({}), ["ELSEVIER_API_KEY"])
        self.assertEqual(elsevier_tdm.missing_required_env({"ELSEVIER_KEY": "k2"}),
                         ["ELSEVIER_INSTTOKEN"])
        self.assertEqual(elsevier_tdm.missing_required_env(
            {"ELSEVIER_KEY": "k2", "ELSEVIER_INSTTOKEN": "t"}), [])
        self.assertEqual(elsevier_tdm.missing_required_env(
            {"ELSEVIER_KEY": "k2", "ELSEVIER_PDF_OPT_IN": "1"}), [])

    def test_pdf_opt_in_truthy_values(self):
        for value in ("1", "true", "TRUE", "yes", "on", " On "):
            self.assertTrue(elsevier_tdm.pdf_opt_in({"ELSEVIER_PDF_OPT_IN": value}), value)
        for value in ("", "0", "false", "no", "off", "maybe"):
            self.assertFalse(elsevier_tdm.pdf_opt_in({"ELSEVIER_PDF_OPT_IN": value}), value)

    def test_insttoken_aliases(self):
        self.assertEqual(elsevier_tdm.insttoken({"ELSEVIER_INSTTOKEN": "t1"}), "t1")
        self.assertEqual(elsevier_tdm.insttoken({"ELSEVIER_INST_TOKEN": "t2"}), "t2")
        self.assertEqual(elsevier_tdm.insttoken({}), "")

    def test_no_key_means_disabled_and_zero_network(self):
        adapter = elsevier_tdm.ElsevierTDMAdapter(None, key="")
        self.assertFalse(adapter.enabled)
        result = adapter.fetch(doi="10.1016/j.cell.2020.01.001")
        self.assertTrue(result.skipped)
        self.assertEqual(result.code, "SKIPPED_NO_KEY")

    def test_personal_key_only_is_preview_risk(self):
        """只持个人 Key：默认禁用，fetch 不发请求，返回 SKIPPED_PREVIEW_RISK。"""
        adapter = elsevier_tdm.ElsevierTDMAdapter(None, key=ELSEVIER_KEY, opt_in=False)
        self.assertTrue(adapter.preview_risk)
        self.assertFalse(adapter.enabled)
        result = adapter.fetch(doi="10.1016/j.gep.2007.10.009")
        self.assertTrue(result.skipped)
        self.assertEqual(result.code, "SKIPPED_PREVIEW_RISK")
        self.assertEqual(result.candidates, [])

    def test_insttoken_or_opt_in_unlocks_the_source(self):
        with_inst = elsevier_tdm.ElsevierTDMAdapter(
            None, key=ELSEVIER_KEY, inst_token=ELSEVIER_INST, opt_in=False)
        self.assertTrue(with_inst.enabled)
        self.assertFalse(with_inst.preview_risk)
        opted_in = elsevier_tdm.ElsevierTDMAdapter(
            None, key=ELSEVIER_KEY, inst_token="", opt_in=True)
        self.assertTrue(opted_in.enabled)

    def test_prefix_gate_and_url_shape(self):
        adapter = elsevier_tdm.ElsevierTDMAdapter(
            None, key=ELSEVIER_KEY, inst_token=ELSEVIER_INST)
        self.assertEqual(adapter.fetch(doi="10.1002/advs.1").code, "NO_OA_CANDIDATE")
        result = adapter.fetch(doi="10.1016/J.CELL.2020.01.001")
        candidate = result.candidates[0]
        self.assertEqual(candidate.note, "elsevier_tdm_pdf")
        # Elsevier 要求 DOI 保持裸斜杠（路径两段）。
        self.assertIn("/content/article/doi/10.1016/J.CELL.2020.01.001", candidate.url)
        self.assertNotIn(ELSEVIER_KEY, candidate.url)

    def test_create_source_picks_up_aliases(self):
        adapter = elsevier_tdm.create_source(_Ctx({
            "ELSEVIER_KEY": ELSEVIER_KEY, "ELSEVIER_INSTTOKEN": ELSEVIER_INST}))
        self.assertTrue(adapter.enabled)
        self.assertEqual(adapter.key, ELSEVIER_KEY)
        self.assertEqual(adapter.inst_token, ELSEVIER_INST)

    def test_create_source_opt_in_alias(self):
        adapter = elsevier_tdm.create_source(_Ctx({
            "ELSEVIER_KEY": ELSEVIER_KEY, "ELSEVIER_PDF_OPT_IN": "yes"}))
        self.assertTrue(adapter.enabled)
        self.assertTrue(adapter.opt_in)


# --------------------------------------------------------------------------- #
# 2. 注册中心：别名感知的 missing_env / effective_enabled、优先级档位
# --------------------------------------------------------------------------- #
class RegistryAliasTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.paths = init_portable_root(Path(self._tmp.name) / "portable")
        self.config = PortableConfig()

    def _row(self, name):
        return next(row for row in reg.list_sources(self.paths, self.config)
                    if row["name"] == name)

    def test_alias_env_marks_source_ready(self):
        with _env(TDM_API_TOKEN=WILEY_TOKEN, ELSEVIER_KEY=ELSEVIER_KEY,
                  ELSEVIER_INSTTOKEN=ELSEVIER_INST):
            wiley_row = self._row("wiley_tdm")
            elsevier_row = self._row("elsevier_tdm")
        self.assertEqual(wiley_row["missing_env"], [])
        self.assertTrue(wiley_row["effective_enabled"])
        self.assertEqual(elsevier_row["missing_env"], [])
        self.assertTrue(elsevier_row["effective_enabled"])

    def test_personal_elsevier_key_alone_is_not_effective(self):
        """V2.9.1：只有个人 Key 时 sources list 必须诚实显示"缺 Insttoken"。"""
        with _env(ELSEVIER_KEY=ELSEVIER_KEY):
            row = self._row("elsevier_tdm")
        self.assertEqual(row["missing_env"], ["ELSEVIER_INSTTOKEN"])
        self.assertFalse(row["effective_enabled"])

    def test_pdf_opt_in_makes_personal_key_effective(self):
        with _env(ELSEVIER_KEY=ELSEVIER_KEY, ELSEVIER_PDF_OPT_IN="1"):
            row = self._row("elsevier_tdm")
        self.assertEqual(row["missing_env"], [])
        self.assertTrue(row["effective_enabled"])

    def test_no_env_reports_canonical_missing_name(self):
        with _env():
            wiley_row = self._row("wiley_tdm")
            elsevier_row = self._row("elsevier_tdm")
        self.assertEqual(wiley_row["missing_env"], ["WILEY_TDM_TOKEN"])
        self.assertFalse(wiley_row["effective_enabled"])
        self.assertEqual(elsevier_row["missing_env"], ["ELSEVIER_API_KEY"])
        self.assertFalse(elsevier_row["effective_enabled"])

    def test_build_source_chain_enables_tdm_with_alias_env(self):
        with _env(TDM_API_TOKEN=WILEY_TOKEN, ELSEVIER_KEY=ELSEVIER_KEY,
                  ELSEVIER_INSTTOKEN=ELSEVIER_INST):
            chain = reg.build_source_chain(self.paths, PortableConfig())
        order = {adapter.name: adapter for adapter in chain.order}
        self.assertTrue(order["wiley_tdm"].enabled)
        self.assertTrue(order["elsevier_tdm"].enabled)
        with _env():
            chain = reg.build_source_chain(self.paths, PortableConfig())
        order = {adapter.name: adapter for adapter in chain.order}
        self.assertFalse(order["wiley_tdm"].enabled)
        self.assertFalse(order["elsevier_tdm"].enabled)

    def test_build_source_chain_keeps_preview_risk_source_disabled(self):
        with _env(ELSEVIER_KEY=ELSEVIER_KEY):
            chain = reg.build_source_chain(self.paths, PortableConfig())
        order = {adapter.name: adapter for adapter in chain.order}
        self.assertFalse(order["elsevier_tdm"].enabled,
                         "只持个人 Key 时必须默认关闭，避免 24MB 单页预览空耗")

    def test_disabled_config_still_wins(self):
        with _env(TDM_API_TOKEN=WILEY_TOKEN):
            row = next(row for row in reg.list_sources(
                self.paths, PortableConfig(disabled_sources=["wiley_tdm"]))
                if row["name"] == "wiley_tdm")
        self.assertFalse(row["enabled"])
        self.assertFalse(row["effective_enabled"])

    def test_candidate_priority_sits_between_free_oa_and_publishers(self):
        free = Candidate("openalex_content", "https://content.openalex.org/w.pdf",
                         note="openalex_content_pdf")
        pmc = Candidate("europepmc", "https://europepmc.org/articles/PMC1/pdf",
                        note="pmc_pdf")
        wiley = Candidate("wiley_tdm", "https://api.wiley.com/onlinelibrary/tdm/v1/articles/x",
                          note="wiley_tdm_pdf")
        elsevier = Candidate("elsevier_tdm", "https://api.elsevier.com/content/article/doi/x",
                             note="elsevier_tdm_pdf")
        publisher = Candidate("publisher", "https://onlinelibrary.wiley.com/doi/pdf/10.1002/x",
                              note="oa_pdf")
        self.assertEqual(candidate_priority(free), -1)
        self.assertEqual(candidate_priority(pmc), 0)
        self.assertEqual(candidate_priority(wiley), 1)
        self.assertEqual(candidate_priority(elsevier), 1)
        self.assertEqual(candidate_priority(publisher), 2)
        ordered = sorted([publisher, wiley, pmc, free, elsevier], key=candidate_priority)
        self.assertEqual([item.source for item in ordered],
                         ["openalex_content", "europepmc", "wiley_tdm",
                          "elsevier_tdm", "publisher"])

    def test_host_based_priority_without_note(self):
        bare = Candidate("x", "https://api.elsevier.com/content/article/doi/10.1016/x")
        self.assertEqual(candidate_priority(bare), 1)

    def test_tdm_credential_params_are_stripped_from_urls(self):
        # sanitize_url 是"直接删除"敏感参数，比打码更彻底——日志里连键名都不留。
        self.assertEqual(sanitize_url("https://api.elsevier.com/x?insttoken=secret"),
                         "https://api.elsevier.com/x")
        self.assertEqual(
            sanitize_url("https://api.wiley.com/x?wiley-tdm-client-token=secret&doi=1"),
            "https://api.wiley.com/x?doi=1")


# --------------------------------------------------------------------------- #
# 3. Wiley 302 跨端口重定向：Token 绝不跟着跳转走
# --------------------------------------------------------------------------- #
class WileyRedirectTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.paths = init_portable_root(Path(self._tmp.name) / "portable")
        self.config = PortableConfig()
        self.workspace = TempWorkspace(self.paths, self.config)

    def _downloader(self, **kwargs):
        downloader = StreamDownloader(self.workspace, _NoDb(), self.config,
                                      sleep=lambda _s: None, **kwargs)
        self.addCleanup(downloader._keepalive.close)
        return downloader

    def test_token_is_stripped_on_cross_host_redirect(self):
        with _Server({"/w.pdf": ("pdf", PDF_STUB, "application/pdf")}) as storage:
            with _Server({"/article": ("redirect", storage.base + "/w.pdf")}) as api:
                # 两个端口同属 127.0.0.1：只有"跨端口"这一条能区分它们。
                downloader = self._downloader(wiley_tdm_hosts=("127.0.0.1",))
                with _env(WILEY_TDM_CLIENT_TOKEN=WILEY_TOKEN):
                    outcome, attempts = downloader.download_isolated(
                        job_id=1, item_id=1, doi="10.1002/x",
                        url=api.base + "/article", source="wiley_tdm")
                self.assertTrue(outcome.ok, outcome)
                self.assertEqual(outcome.code, "DOWNLOADED")
                self.assertTrue(attempts)

                api_headers = api.headers_for("/article")
                storage_headers = storage.headers_for("/w.pdf")
        self.assertEqual(api_headers.get("wiley-tdm-client-token"), WILEY_TOKEN,
                         "目标 API 域必须收到机构 Token")
        self.assertNotIn("wiley-tdm-client-token", storage_headers,
                         "302 跳到外部存储域时必须剥掉 Token")
        # 零残留：临时槽 meta、日志、DB 文件里都不许出现 Token 明文。
        for path in _all_files(self.paths.root):
            if path.suffix == ".part":
                continue
            self.assertNotIn(WILEY_TOKEN.encode("utf-8"), path.read_bytes(),
                             "凭证不得落到 %s" % path)


# --------------------------------------------------------------------------- #
# 4. Elsevier 端到端：精确 Accept + 双凭证头、XML 合同、状态码映射
# --------------------------------------------------------------------------- #
class ElsevierEndToEndTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.paths = init_portable_root(Path(self._tmp.name) / "portable")
        self.config = PortableConfig()
        self.workspace = TempWorkspace(self.paths, self.config)
        self.db = Database(self.paths.root)
        self.addCleanup(self.db.close)

    def _downloader(self):
        downloader = StreamDownloader(self.workspace, self.db, self.config,
                                      sleep=lambda _s: None,
                                      elsevier_tdm_hosts=("127.0.0.1",))
        self.addCleanup(downloader._keepalive.close)
        return downloader

    def test_pdf_with_exact_accept_and_both_credential_headers(self):
        with _Server({"/article": ("pdf", PDF_STUB, "application/pdf")}) as server:
            downloader = self._downloader()
            with _env(ELSEVIER_KEY=ELSEVIER_KEY, ELSEVIER_INSTTOKEN=ELSEVIER_INST):
                outcome, attempts = downloader.download_isolated(
                    job_id=2, item_id=2, doi="10.1016/x",
                    url=server.base + "/article", source="elsevier_tdm")
            headers = server.headers_for("/article")
        self.assertTrue(outcome.ok, outcome)
        self.assertEqual(headers.get("x-els-apikey"), ELSEVIER_KEY)
        self.assertEqual(headers.get("x-els-insttoken"), ELSEVIER_INST)
        self.assertEqual(headers.get("accept"), "application/pdf",
                         "Accept 必须精确为 application/pdf，带 */* 会让 Elsevier 返回 XML")
        self.assertNotIn(",,", headers.get("accept"))
        for secret in (ELSEVIER_KEY, ELSEVIER_INST):
            self.assertNotIn(secret, json.dumps(attempts))
            for path in _all_files(self.paths.root):
                if path.suffix == ".part":
                    continue
                self.assertNotIn(secret.encode("utf-8"), path.read_bytes(),
                                 "凭证不得落到 %s" % path)

    def test_xml_contract_is_rejected_with_zero_bytes(self):
        with _Server({"/article": ("pdf", XML_STUB, "application/xml")}) as server:
            outcome, attempts = self._downloader().download_isolated(
                job_id=3, item_id=3, doi="10.1016/x",
                url=server.base + "/article", source="elsevier_tdm")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.code, "HTML_NOT_PDF")
        self.assertEqual(outcome.bytes_written, 0, "XML 正文一个字节都不许落盘")
        self.assertEqual([p.name for p in Path(self.paths.temp).iterdir()], [],
                         "空槽必须清理干净，不能留成可续传")
        self.assertEqual(attempts[-1]["code"], "HTML_NOT_PDF")

    def test_json_error_body_is_rejected(self):
        with _Server({"/article": ("pdf", b'{"error":"nope"}', "application/json")}) as server:
            outcome, _attempts = self._downloader().download_isolated(
                job_id=4, item_id=4, doi="10.1016/x", url=server.base + "/article")
        self.assertEqual(outcome.code, "HTML_NOT_PDF")

    def test_status_code_mapping(self):
        cases = {401: "HTTP_401", 403: "FORBIDDEN", 406: "HTTP_406", 429: "RATE_LIMITED"}
        for status, expected in cases.items():
            with _Server({"/article": ("status", status)}) as server:
                outcome, attempts = self._downloader().download_isolated(
                    job_id=5, item_id=status, doi="10.1016/x",
                    url=server.base + "/article", source="elsevier_tdm",
                    max_attempts=1)
            self.assertEqual(outcome.code, expected, status)
            self.assertEqual(outcome.http_status, status)
            self.assertEqual(attempts[-1]["code"], expected)

    def test_content_type_sets_stay_backwards_compatible(self):
        self.assertIn("text/html", HTML_CONTENT_TYPES)
        for value in ("application/xml", "text/xml", "application/json"):
            self.assertIn(value, NON_PDF_CONTENT_TYPES)


# --------------------------------------------------------------------------- #
# 5. 按域礼貌限速
# --------------------------------------------------------------------------- #
class HostPacingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.paths = init_portable_root(Path(self._tmp.name) / "portable")
        self.config = PortableConfig()

    def test_three_concurrent_threads_are_throttled(self):
        waits = []
        lock = threading.Lock()

        def record(seconds):
            with lock:
                waits.append(float(seconds))

        workspace = TempWorkspace(self.paths, self.config)
        downloader = StreamDownloader(workspace, _NoDb(), self.config, sleep=record,
                                      wiley_tdm_hosts=("127.0.0.1",))
        self.addCleanup(downloader._keepalive.close)

        with _Server({"*": ("pdf", PDF_STUB, "application/pdf")}) as server:
            errors = []

            def worker(index):
                try:
                    downloader.download_isolated(
                        job_id=6, item_id=index, doi="10.1002/x",
                        url=server.base + "/w%d.pdf" % index, source="wiley_tdm")
                except Exception as exc:  # noqa: BLE001 - 线程内异常要带回主线程
                    errors.append(exc)

            with _env(WILEY_TDM_TOKEN=WILEY_TOKEN):
                threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(10)
            arrived = len(server.requests)
        self.assertEqual(errors, [])
        self.assertEqual(arrived, 3, "三条并发请求必须都到达服务端")
        throttled = [wait for wait in waits if wait >= 9.0]
        self.assertGreaterEqual(len(throttled), 2,
                                "3 个并发线程必须触发按域间隔预约（Wiley 官方窗口 10s/篇）")

    def test_no_pacing_for_unrelated_hosts(self):
        waits = []
        workspace = TempWorkspace(self.paths, self.config)
        downloader = StreamDownloader(workspace, _NoDb(), self.config,
                                      sleep=lambda seconds: waits.append(seconds))
        self.addCleanup(downloader._keepalive.close)
        with _Server({"*": ("pdf", PDF_STUB, "application/pdf")}) as server:
            downloader.download_isolated(job_id=7, item_id=1, doi="10.1/x",
                                         url=server.base + "/p.pdf")
        self.assertEqual(waits, [], "非 TDM 域不得被限速")


# --------------------------------------------------------------------------- #
# 6. peek_text 不带机构头、落地页展开对 API 域止损
# --------------------------------------------------------------------------- #
class PeekAndLandingTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.paths = init_portable_root(Path(self._tmp.name) / "portable")
        self.config = PortableConfig()

    def test_peek_text_sends_no_institutional_credentials(self):
        workspace = TempWorkspace(self.paths, self.config)
        downloader = StreamDownloader(workspace, _NoDb(), self.config,
                                      sleep=lambda _s: None,
                                      wiley_tdm_hosts=("127.0.0.1",),
                                      elsevier_tdm_hosts=("127.0.0.1",))
        self.addCleanup(downloader._keepalive.close)
        with _Server({"*": ("pdf", b"<html>landing</html>", "text/html")}) as server:
            with _env(WILEY_TDM_TOKEN=WILEY_TOKEN, ELSEVIER_KEY=ELSEVIER_KEY,
                      ELSEVIER_INSTTOKEN=ELSEVIER_INST):
                text = downloader.peek_text(server.base + "/landing")
            headers = server.headers_for("/landing")
        self.assertIsNotNone(text)
        self.assertNotIn("wiley-tdm-client-token", headers)
        self.assertNotIn("x-els-apikey", headers)
        self.assertNotIn("x-els-insttoken", headers)

    def test_landing_expansion_skips_tdm_api_hosts(self):
        from litman.acquisition.downloader import DownloadOutcome
        html = DownloadOutcome(False, "HTML_NOT_PDF", http_status=200)
        for url in ("https://api.wiley.com/onlinelibrary/tdm/v1/articles/10.1002%2Fx",
                    "https://api.elsevier.com/content/article/doi/10.1016/x"):
            candidate = Candidate("tdm", url, note="wiley_tdm_pdf")
            self.assertFalse(orchestrator._landing_expansion_allowed(
                candidate, url, html), url)
        # 普通开放仓储仍然允许展开一跳。
        open_url = "https://eprints.example.org/item/1"
        self.assertTrue(orchestrator._landing_expansion_allowed(
            Candidate("repo", open_url, note="oa_landing"), open_url, html))


# --------------------------------------------------------------------------- #
# 7. V2.9.1：`_run_mirrors` 对 Elsevier 单页预览兜底拒收
# --------------------------------------------------------------------------- #
class PreviewRejectionTests(unittest.TestCase):
    """即使显式 opt-in，1 页 PDF 也绝不能当成功归档。"""

    ELSEVIER_URL = "https://api.elsevier.com/content/article/doi/10.1016/j.gep.2007.10.009"
    REPO_URL = "https://repo.example.org/full.pdf"

    def _validation(self, pages):
        validation = mock.Mock()
        validation.passed = True
        validation.decision = "VERIFIED"
        validation.tech = mock.Mock()
        validation.tech.page_count = pages
        return validation

    def _run(self, pages_by_url, candidates):
        from litman.acquisition.downloader import DownloadOutcome

        def download_fn(**kwargs):
            return DownloadOutcome(True, "DOWNLOADED", path=kwargs["url"]), []

        def fake_validate(path, target, **kwargs):
            return self._validation(pages_by_url[path])

        record = mock.Mock(doi="10.1016/j.gep.2007.10.009")
        state = orchestrator._new_mirror_state()
        with mock.patch.object(orchestrator, "validate_candidate",
                               side_effect=fake_validate):
            hit = orchestrator._run_mirrors(
                list(candidates), state=state, record=record, item_id=1,
                downloader=None, db=None, validator_backend=None, target=None,
                library_id="", download_fn=download_fn, attempt_sink=[])
        return hit, state

    def _elsevier(self):
        return Candidate("elsevier_tdm", self.ELSEVIER_URL, note="elsevier_tdm_pdf")

    def _repo(self):
        return Candidate("repo", self.REPO_URL, note="oa_pdf")

    def test_single_page_preview_is_rejected_and_next_mirror_wins(self):
        hit, state = self._run({self.ELSEVIER_URL: 1, self.REPO_URL: 2},
                               [self._elsevier(), self._repo()])
        self.assertIsNotNone(hit, "必须继续尝试后续镜像")
        self.assertEqual(hit["path"], self.REPO_URL)
        self.assertEqual(state["worst"]["code"], "PREVIEW_PDF_ONLY")

    def test_single_page_preview_alone_ends_as_failure(self):
        hit, state = self._run({self.ELSEVIER_URL: 1}, [self._elsevier()])
        self.assertIsNone(hit, "唯一的候选是单页预览时必须判失败，不能归档")
        self.assertEqual(state["worst"]["code"], "PREVIEW_PDF_ONLY")

    def test_multi_page_elsevier_pdf_passes(self):
        hit, state = self._run({self.ELSEVIER_URL: 18}, [self._elsevier()])
        self.assertIsNotNone(hit)
        self.assertEqual(hit["path"], self.ELSEVIER_URL)
        self.assertIsNone(state["worst"])

    def test_other_sources_are_not_page_filtered(self):
        """一页的开放仓储 PDF 是合法的（短文/图录），只对 elsevier_tdm 设卡。"""
        hit, state = self._run({self.REPO_URL: 1}, [self._repo()])
        self.assertIsNotNone(hit)
        self.assertEqual(hit["path"], self.REPO_URL)
        self.assertIsNone(state["worst"])


if __name__ == "__main__":
    unittest.main()
