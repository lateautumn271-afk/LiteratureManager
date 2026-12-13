"""V3.0 Wave 3 验收：人工核实闭环、校园网直连源、Stage-3 第二轮补齐。

守五件事：

1. **单条 DOI 查询**（``POST /api/discover/lookup-doi``）：非法 DOI 必须 400
   ``E_BAD_DOI``，注册接口查不到就是 ``found=False``（绝不编造字段），网络异常
   变成 502 而不是 500 崩掉整个 UI；
2. **校园网直连源**只做确定性 URL 构造、一个请求都不发，且绝不把 ACS / Wiley /
   Elsevier / Science / PNAS / T&F / AIP / RSC 这些带人机验证的站点拉进来；
3. **Cookie 只在同站传播**：同主机/同注册域才带，第三方主机继续剥离；
4. **新增出版商的档位**一致（前缀识别、人类处理倾向、界面显示名）；
5. **Pass 2 提示词**单行、含端口与路径、明确"不自动点击/不等待"。

全部离线：注册接口用注入的替身，Chrome 用假探测器，没有任何真实外网请求。
"""

import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.acquisition import builtin_sources  # noqa: E402
from litman.acquisition.builtin_sources import campus_direct  # noqa: E402
from litman.acquisition.downloader import StreamDownloader  # noqa: E402
from litman.acquisition.temp_workspace import TempWorkspace  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.acquisition.source_sdk import PLUGIN_API_VERSION, parse_manifest  # noqa: E402
from litman.keepalive import (  # noqa: E402
    KeepAlivePool,
    _carry_cookies,
    cookies_for_target,
    registrable_suffix,
    same_site_hosts,
)
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.reporting import exporter  # noqa: E402
from litman.server import pipeline_manager as pm  # noqa: E402
from litman.server import stage3_bridge as bridge_mod  # noqa: E402
from litman.server.auth import AccessGuard  # noqa: E402
from litman.server.stage3_bridge import (  # noqa: E402
    Stage3Bridge,
    add_routes as add_stage3_routes,
    display_publisher,
    stage3_resume_prompt,
)


# --------------------------------------------------------------------------- #
# 1. 校园网直连：确定性 URL，零网络
# --------------------------------------------------------------------------- #
class CampusDirectSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.adapter = campus_direct.CampusDirectAdapter()

    def test_manifest_matches_the_plugin_contract(self):
        manifest = parse_manifest(campus_direct.PLUGIN_MANIFEST, builtin=True)
        self.assertEqual(manifest.api_version, PLUGIN_API_VERSION)
        self.assertEqual(manifest.name, "campus_direct")
        self.assertTrue(manifest.builtin)
        self.assertEqual(list(manifest.required_env), [], "直连源不该要任何密钥")

    def test_registered_last_so_the_oauth_and_open_sources_stay_first(self):
        self.assertEqual(builtin_sources.BUILTIN_NAMES[-1], "campus_direct")
        self.assertEqual([spec["name"] for spec in builtin_sources.BUILTIN_SPECS],
                         list(builtin_sources.BUILTIN_NAMES))
        # V4.0 Wave 36A 在 campus_direct 之前插入两个中文 L1 公益源（ncpssd /
        # pubscholar）：12 → 14。语义没变——"零网络直连恒排最末"这一条仍在守。
        self.assertEqual(len(builtin_sources.BUILTIN_NAMES), 14)

    def test_springer_families_map_to_the_content_endpoint(self):
        for prefix in ("10.1007/", "10.1023/", "10.1186/", "10.1057/", "10.1134/"):
            doi = prefix + "some-article-2020"
            url, note = campus_direct.direct_pdf_url(doi)
            self.assertEqual(url, "https://link.springer.com/content/pdf/%s.pdf" % doi, prefix)
            self.assertEqual(note, "campus_pdf", prefix)

    def test_nature_single_segment_becomes_the_article_pdf(self):
        url, note = campus_direct.direct_pdf_url("10.1038/s41586-020-2649-2")
        self.assertEqual(url, "https://www.nature.com/articles/s41586-020-2649-2.pdf")
        self.assertEqual(note, "campus_pdf")

    def test_nature_series_with_a_slash_is_not_guessed(self):
        self.assertEqual(campus_direct.nature_pdf_url("10.1038/s41586/xyz"), "")
        self.assertEqual(campus_direct.nature_pdf_url("10.1038/"), "")
        self.assertEqual(campus_direct.direct_pdf_url("10.1038/s41586/xyz"), ("", ""))

    def test_wiley_acs_elsevier_and_friends_are_never_mapped_here(self):
        """这些站点的人机验证只能由用户在可见 Chrome 里自己过，绝不提前猜 URL。"""
        forbidden = ("10.1021/", "10.1002/", "10.1016/", "10.1126/", "10.1073/",
                     "10.1080/", "10.1063/", "10.1039/", "10.1103/", "10.1056/",
                     "10.1146/", "10.1152/", "10.1093/", "10.1017/", "10.1088/",
                     "10.1145/", "10.1109/", "10.1177/", "10.2307/")
        for prefix in forbidden:
            self.assertEqual(campus_direct.direct_pdf_url(prefix + "x"), ("", ""), prefix)
        for prefix in forbidden:
            self.assertFalse(
                any(prefix.startswith(known) for known in campus_direct.SPRINGER_PREFIXES),
                prefix)

    def test_fetch_is_a_pure_translation_with_no_network(self):
        result = self.adapter.fetch(doi="10.1007/s00442-008-1015-0")
        self.assertEqual(result.code, "CANDIDATES")
        self.assertEqual(result.source, "campus_direct")
        self.assertEqual(len(result.candidates), 1)
        candidate = result.candidates[0]
        self.assertEqual(candidate.url,
                         "https://link.springer.com/content/pdf/"
                         "10.1007/s00442-008-1015-0.pdf")
        self.assertEqual(candidate.note, "campus_pdf")
        self.assertEqual(candidate.doi, "10.1007/s00442-008-1015-0")

    def test_fetch_reports_no_candidate_instead_of_raising(self):
        empty = self.adapter.fetch(doi="")
        self.assertEqual(empty.code, "NO_OA_CANDIDATE")
        self.assertEqual(empty.candidates, [])

        off_scope = self.adapter.fetch(doi="10.1021/acsomega.9b00270")
        self.assertEqual(off_scope.code, "NO_OA_CANDIDATE")
        self.assertEqual(off_scope.candidates, [])
        self.assertIn("Springer", off_scope.detail)

    def test_create_source_returns_a_fetching_adapter(self):
        adapter = campus_direct.create_source(None)
        self.assertEqual(adapter.name, "campus_direct")
        self.assertTrue(callable(adapter.fetch))

    def test_module_never_targets_a_challenge_protected_publisher(self):
        """代码里不能出现需要人机验证的 DOI 前缀，也不能有 sci-hub 的地址。"""
        source = Path(campus_direct.__file__).read_text(encoding="utf-8").casefold()
        for prefix in ("10.1021/", "10.1002/", "10.1016/", "10.1126/",
                       "10.1073/", "10.1080/", "10.1063/", "10.1039/"):
            self.assertNotIn(prefix, source, prefix)
        self.assertNotIn("sci-hub.", source)


class CampusDirectPolitenessTests(unittest.TestCase):
    """学校出口 IP 是共享资源：直连域必须比普通 OA 源慢。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.paths = init_portable_root(base / "portable")
        self.config = PortableConfig()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(base / "library"))
        (base / "library").mkdir(parents=True, exist_ok=True)
        self.workspace = TempWorkspace(self.paths, self.config)

    def tearDown(self) -> None:
        self.db.close()
        self._tmp.cleanup()

    def test_campus_hosts_get_their_own_minimum_interval(self):
        downloader = StreamDownloader(self.workspace, self.db, self.config,
                                      sleep=lambda _s: None)
        intervals = downloader._host_min_intervals
        for host in ("link.springer.com", "www.nature.com"):
            self.assertEqual(intervals[host], campus_direct_min_interval())
        self.assertGreaterEqual(campus_direct_min_interval(), 1.0,
                                "1.5s/篇是本机实测的安全值，不能调得更激进")

    def test_an_explicit_override_still_wins(self):
        downloader = StreamDownloader(self.workspace, self.db, self.config,
                                      sleep=lambda _s: None,
                                      host_min_intervals={"link.springer.com": 0.2})
        self.assertAlmostEqual(downloader._host_min_intervals["link.springer.com"], 0.2)
        self.assertEqual(downloader._host_min_intervals["www.nature.com"],
                         campus_direct_min_interval())


def campus_direct_min_interval() -> float:
    from litman.acquisition.downloader import CAMPUS_DIRECT_MIN_INTERVAL

    return CAMPUS_DIRECT_MIN_INTERVAL


# --------------------------------------------------------------------------- #
# 2. Cookie 只在同站传播
# --------------------------------------------------------------------------- #
class CookieScopingTests(unittest.TestCase):
    def test_registrable_suffix_keeps_the_last_two_labels(self):
        self.assertEqual(registrable_suffix("link.springer.com"), "springer.com")
        self.assertEqual(registrable_suffix("WWW.Nature.COM"), "nature.com")
        self.assertEqual(registrable_suffix("localhost"), "")

    def test_same_site_accepts_siblings_but_not_public_suffixes(self):
        self.assertTrue(same_site_hosts("link.springer.com", "www.springer.com"))
        self.assertTrue(same_site_hosts("www.nature.com", "idp.nature.com"))
        self.assertFalse(same_site_hosts("link.springer.com", "npg.com"))
        self.assertFalse(same_site_hosts("a.example.co.uk", "b.other.co.uk"),
                         "公共后缀（co.uk）下的两个站点不是同站")

    def test_host_only_cookie_is_carried_only_within_the_same_host(self):
        raw = [("Set-Cookie", "sess=abc; Path=/")]
        same = cookies_for_target(raw, from_host="link.springer.com",
                                  to_host="link.springer.com")
        sibling = cookies_for_target(raw, from_host="link.springer.com",
                                     to_host="idp.springer.com")
        foreign = cookies_for_target(raw, from_host="link.springer.com",
                                     to_host="evil.example.com")
        self.assertEqual(same, "sess=abc")
        self.assertEqual(sibling, "", "host-only Cookie 不能送给兄弟主机")
        self.assertEqual(foreign, "")

    def test_explicit_domain_reaches_its_subdomains(self):
        raw = [("Set-Cookie", "sess=abc; Domain=.springer.com; Path=/")]
        self.assertEqual(
            cookies_for_target(raw, from_host="link.springer.com", to_host="idp.springer.com"),
            "sess=abc")
        self.assertEqual(
            cookies_for_target(raw, from_host="link.springer.com", to_host="elsevier.com"), "")

    def test_duplicate_names_collapse_and_expiry_is_dropped(self):
        raw = [("Set-Cookie", "a=1"), ("Set-Cookie", "a=2"),
               ("Set-Cookie", "gone=x; Max-Age=0")]
        self.assertEqual(
            cookies_for_target(raw, from_host="h.test", to_host="h.test"), "a=1")

    def test_third_party_hop_keeps_the_cookie_header_stripped(self):
        headers = {"Cookie": "sess=abc", "Authorization": "Bearer X"}
        carried = _carry_cookies(dict(headers), [],
                                 from_host="link.springer.com", to_host="elsevier.com")
        self.assertEqual(carried, headers, "跨站重定向不得回写任何 Cookie")

    def test_same_host_merges_instead_of_replacing(self):
        raw = [("Set-Cookie", "new=fresh; Path=/")]
        carried = _carry_cookies({"Cookie": "old=stale"}, raw,
                                 from_host="link.springer.com",
                                 to_host="link.springer.com")
        self.assertEqual(carried["Cookie"], "old=stale; new=fresh")


class _CookieHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # 静音
        pass

    def do_GET(self):  # noqa: N802 - http.server 约定
        cfg = self.server.cfg
        cfg["hits"].append(self.path)
        if self.path.startswith("/set-cookie"):
            cfg["cookies"].append(self.headers.get("Cookie", ""))
            target = "http://127.0.0.1:%d/echo" % self.server.server_address[1]
            self.send_response(302)
            self.send_header("Location", target)
            # 一次性 Set-Cookie：正是 Springer 把会话接回来的那种跳转
            self.send_header("Set-Cookie", "bm_sz=session-token; Path=/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        cfg["cookies"].append(self.headers.get("Cookie", ""))
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class CookieRedirectIntegrationTests(unittest.TestCase):
    """真实一跳 302：第一响应种下的 Cookie 必须出现在第二跳请求里。"""

    def setUp(self) -> None:
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _CookieHandler)
        self.httpd.cfg = {"hits": [], "cookies": []}
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def test_the_redirect_carries_the_first_hop_cookie(self):
        pool = KeepAlivePool()
        self.addCleanup(pool.close)
        status, _headers, _body = pool.request(self.base + "/set-cookie")
        self.assertEqual(status, 200)
        self.assertEqual(self.httpd.cfg["cookies"][0], "", "第一跳本来就没有 Cookie")
        self.assertEqual(self.httpd.cfg["cookies"][-1], "bm_sz=session-token",
                         "同主机重定向必须把 Set-Cookie 送进下一跳")


# --------------------------------------------------------------------------- #
# 3. 新增出版商的档位与展示名
# --------------------------------------------------------------------------- #
NEW_PREFIXES = {
    "aip": "10.1063/1.5123456",
    "aps_physiology": "10.1152/ajpcell.00123.2020",
    "annual_reviews": "10.1146/annurev-psych-010419-050815",
    "nejm": "10.1056/NEJMoa2034577",
}


class PublisherPrefixTests(unittest.TestCase):
    def test_each_new_prefix_is_recognised(self):
        for hint, doi in NEW_PREFIXES.items():
            self.assertEqual(exporter.classify_publisher_hint(doi), hint, doi)
            self.assertEqual(exporter.classify_publisher_hint(doi.upper()), hint, doi)

    def test_each_new_publisher_is_human_likely(self):
        for hint in NEW_PREFIXES:
            self.assertEqual(exporter.publisher_tier(hint), "human_likely", hint)
            self.assertEqual(exporter.PUBLISHER_FRICTION_TIER.get(hint), "human_likely", hint)

    def test_they_sort_after_the_low_friction_group(self):
        order = exporter.PUBLISHER_EXECUTION_ORDER
        for hint in NEW_PREFIXES:
            self.assertGreater(order.index(hint), order.index("wiley"), hint)
            self.assertLess(order.index(hint), order.index("unknown"), hint)

    def test_display_names_are_readable(self):
        self.assertEqual(display_publisher("aip"), "AIP")
        self.assertEqual(display_publisher("aps_physiology"), "APS Physiology")
        self.assertEqual(display_publisher("annual_reviews"), "Annual Reviews")
        self.assertEqual(display_publisher("nejm"), "NEJM")
        self.assertEqual(display_publisher("aip,nejm"), "AIP、NEJM")

    def test_display_table_covers_every_known_publisher(self):
        for _prefixes, name in exporter.PUBLISHER_PREFIXES:
            self.assertIn(name, bridge_mod.PUBLISHER_DISPLAY, name)

    def test_legacy_prefixes_did_not_move(self):
        self.assertEqual(exporter.classify_publisher_hint("10.1134/S1063778819010017"),
                         "springer")
        self.assertEqual(exporter.classify_publisher_hint("10.3109/03009740903447044"),
                         "taylor_francis")


# --------------------------------------------------------------------------- #
# 4. Pass 2 提示词
# --------------------------------------------------------------------------- #
class ResumePromptTests(unittest.TestCase):
    def _prompt(self, **kwargs) -> str:
        params = {"manifest": Path("F:/campus_lit/unresolved.json"),
                  "staging": Path("F:/campus_lit/staging_browser"), "port": 9333}
        params.update(kwargs)
        return stage3_resume_prompt(**params)

    def test_it_is_one_line_because_ink_treats_newline_as_enter(self):
        self.assertNotIn("\n", self._prompt())

    def test_it_names_the_port_the_manifest_and_the_staging_dir(self):
        prompt = self._prompt()
        self.assertIn("127.0.0.1:9333", prompt)
        self.assertIn("unresolved.json", prompt)
        self.assertIn("staging_browser", prompt)
        self.assertIn("suggested_filename", prompt)

    def test_it_still_asks_for_the_attention_line(self):
        prompt = self._prompt()
        self.assertIn("[LM_ATTENTION]", prompt)
        self.assertIn("publisher=<出版商>", prompt)
        self.assertIn("reason=<login|terms|captcha|blocked>", prompt)

    def test_it_forbids_automatic_clicking_and_waiting(self):
        prompt = self._prompt()
        self.assertIn("不要自动点击", prompt)
        self.assertIn("不要等待", prompt)
        self.assertIn("跳过", prompt)

    def test_it_says_the_human_already_finished_the_verification(self):
        prompt = self._prompt()
        self.assertIn("人工完成", prompt)
        self.assertIn("Pass 2", prompt)

    def test_publishers_argument_is_honoured_and_has_a_fallback(self):
        self.assertIn("wiley、elsevier", self._prompt(publishers="wiley、elsevier"))
        self.assertIn(bridge_mod.RESUME_PUBLISHERS_FALLBACK, self._prompt())
        self.assertIn(bridge_mod.RESUME_PUBLISHERS_FALLBACK, self._prompt(publishers="  "))

    def test_it_never_mentions_scihub(self):
        lowered = self._prompt().casefold()
        self.assertNotIn("sci-hub", lowered)
        self.assertNotIn("scihub", lowered)


# --------------------------------------------------------------------------- #
# 5. POST /api/stage3/resume
# --------------------------------------------------------------------------- #
class ResumeEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = init_portable_root(Path(self._tmp.name) / "portable").root
        self.bridge = Stage3Bridge(self.root)
        app = web.Application()
        add_stage3_routes(app, self.bridge)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self._tmp.cleanup()

    async def test_missing_manifest_is_a_400_not_a_crash(self):
        # 这台机器上可能真的存在 campus_lit 清单，所以把状态钉成"没有清单"，
        # 让这条用例只验证判定分支，不受本机目录影响。
        empty = {"chrome_port": 9333, "chrome_running": False, "campus_lit_dir": "",
                 "campus_lit_dir_exists": False, "staging_dir": "", "staging_pdf_count": 0,
                 "manifest_path": "", "chrome_script": "", "chrome_script_exists": False,
                 "chrome_browser": "", "chrome_browser_family": "", "chrome_profile_dir": ""}
        with mock.patch.object(bridge_mod, "_status_safe", lambda _bridge: dict(empty)):
            response = await self.client.post("/api/stage3/resume")
            payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"], "E_MANIFEST_MISSING")

    async def test_a_manifest_that_vanished_is_also_400(self):
        response = await self.client.post(
            "/api/stage3/resume",
            json={"manifest": str(self.root / "nowhere" / "unresolved.json")})
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"], "E_MANIFEST_MISSING")

    async def test_a_real_manifest_returns_the_second_round_prompt(self):
        manifest = self.root / "reports" / "unresolved.json"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text('{"schema": "x", "items": []}', encoding="utf-8")
        response = await self.client.post(
            "/api/stage3/resume",
            json={"manifest": str(manifest),
                  "staging": str(self.root / "campus_lit" / "staging_browser"),
                  "publishers": "wiley"})
        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(payload["ok"])
        self.assertIn("Pass 2", payload["prompt"])
        self.assertIn("wiley", payload["prompt"])
        self.assertEqual(payload["manifest_path"], str(manifest))
        self.assertTrue(payload["staging_dir"].endswith("staging_browser"))
        self.assertIn("chrome_running", payload)
        self.assertEqual(payload["port"], 9333)


# --------------------------------------------------------------------------- #
# 6. POST /api/discover/lookup-doi
# --------------------------------------------------------------------------- #
class LookupDoiEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "portable"
        self.calls: list = []

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    def _manager(self, fn) -> pm.PipelineManager:
        manager = pm.PipelineManager(self.root, lookup_doi_fn=fn)
        app = web.Application()
        pm.add_routes(app, manager, AccessGuard())
        return manager, app

    async def _client(self, fn):
        _manager, app = self._manager(fn)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_a_full_record_is_trimmed_to_what_the_panel_shows(self):
        def fn(doi):
            self.calls.append(doi)
            return {"title": "Chromatin assembly", "authors": ["Ann Lee", "Bo Chen"],
                    "first_author_family": "Lee", "year": 2019,
                    "journal": "Cell", "volume": "12", "pages": "1-9",
                    "kind": "ARTICLE", "junk": "never returned"}

        client = await self._client(fn)
        response = await client.post("/api/discover/lookup-doi",
                                     json={"doi": "10.1016/j.cell.2019.01.001"})
        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertTrue(payload["found"])
        self.assertEqual(payload["doi"], "10.1016/j.cell.2019.01.001")
        self.assertEqual(payload["metadata"]["title"], "Chromatin assembly")
        self.assertEqual(payload["metadata"]["authors"], ["Ann Lee", "Bo Chen"])
        self.assertEqual(payload["metadata"]["first_author_family"], "Lee")
        self.assertEqual(payload["metadata"]["year"], 2019)
        self.assertNotIn("junk", payload["metadata"])

    async def test_the_doi_is_normalised_before_it_leaves(self):
        client = await self._client(lambda doi: self.calls.append(doi) or {})
        await client.post("/api/discover/lookup-doi",
                          json={"doi": "https://doi.org/10.1038/S41586-020-2649-2"})
        self.assertEqual(self.calls, ["10.1038/s41586-020-2649-2"])

    async def test_a_prefix_only_input_is_normalised_too(self):
        client = await self._client(lambda doi: self.calls.append(doi) or {})
        await client.post("/api/discover/lookup-doi",
                          json={"doi": "doi: 10.1038/s41586-020-2649-2"})
        self.assertEqual(self.calls, ["10.1038/s41586-020-2649-2"])

    async def test_an_illegal_doi_is_a_400_with_a_stable_code(self):
        client = await self._client(lambda doi: {})
        for bad in ("", "not-a-doi", "10.1/x", "https://example.com/paper", None, 42):
            response = await client.post("/api/discover/lookup-doi", json={"doi": bad})
            payload = await response.json()
            self.assertEqual(response.status, 400, bad)
            self.assertEqual(payload["error"], "E_BAD_DOI", bad)
        self.assertEqual(self.calls, [], "非法 DOI 绝不能打到注册接口")

    async def test_nothing_found_is_found_false_with_empty_metadata(self):
        client = await self._client(lambda doi: {})
        response = await client.post("/api/discover/lookup-doi",
                                     json={"doi": "10.9999/nothing.2020.1"})
        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertFalse(payload["found"])
        self.assertEqual(payload["metadata"]["title"], "")
        self.assertEqual(payload["metadata"]["authors"], [])
        self.assertIsNone(payload["metadata"]["year"])

    async def test_a_title_alone_is_enough_to_count_as_found(self):
        client = await self._client(lambda doi: {"title": "Only a title"})
        payload = await (await client.post(
            "/api/discover/lookup-doi", json={"doi": "10.1007/s00442-008-1015-0"})).json()
        self.assertTrue(payload["found"])
        self.assertEqual(payload["metadata"]["authors"], [])

    async def test_a_network_failure_is_a_502_not_a_500(self):
        def boom(doi):
            raise OSError("network down")

        client = await self._client(boom)
        response = await client.post("/api/discover/lookup-doi",
                                     json={"doi": "10.1007/s00442-008-1015-0"})
        payload = await response.json()
        self.assertEqual(response.status, 502)
        self.assertEqual(payload["error"], "E_LOOKUP_FAILED")

    async def test_malformed_json_is_rejected_before_any_lookup(self):
        client = await self._client(lambda doi: {})
        response = await client.post("/api/discover/lookup-doi", data=b"{not json")
        payload = await response.json()
        self.assertEqual(response.status, 400)
        self.assertEqual(payload["error"], "E_BAD_JSON")
        self.assertEqual(self.calls, [])

    async def test_lookup_never_touches_the_database_or_the_pipeline(self):
        manager, _app = self._manager(lambda doi: {"title": "T"})
        self.assertEqual(manager.state, pm.IDLE)
        self.assertEqual(manager.lookup_doi("10.1007/s00442-008-1015-0")["found"], True)
        self.assertEqual(manager.state, pm.IDLE, "查询不得改变流水线状态")
        self.assertFalse((self.root / ".litman.lock").exists(), "查询不得加锁")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
