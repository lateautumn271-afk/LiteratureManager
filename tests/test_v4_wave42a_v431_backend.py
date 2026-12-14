"""V4.3.1 Wave 42A 验收：四组纯后端改动，全部离线。

1. **环境变量实时回退 + aria2 鉴权诊断**：``read_env_var`` 先看 ``os.environ``
   （空串也算"显式设空"，用它彻底屏蔽宿主注册表），Windows 上再退回注册表；
   鉴权失败要报 ``E_DOWNLOADER_AUTH`` 并给出三种可操作中文诊断，且**永不回显密钥**。
2. **知网 CDP 引擎**：详情 URL 透传、异步渲染轮询、``Browser.setDownloadBehavior``
   优先与降级、用户暂停 ``PAUSED``、``stop`` 秒级中断、快照新字段。
3. **跨库迁移**：只读计划、同哈希跳过、同名避碰、审批门、执行后归属更新、回滚、
   路径穿越。
4. **界面状态持久化**：``ui_page_layouts`` / ``ui_terminal_sizes`` 四条上限与兼容。

几条刻意的约束：不连真实 Chrome、不打真实 Motrix、不读开发机注册表、不写死任何
commit SHA；所有"网络"都是 127.0.0.1 上的本地假服务。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from aiohttp import web  # noqa: E402
from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman import env_lookup  # noqa: E402
from litman.acquisition import cnki_cdp as cnki  # noqa: E402
from litman.acquisition import external_downloaders as downloaders  # noqa: E402
from litman.acquisition import shadow_annas  # noqa: E402
from litman.acquisition.cdp_client import CdpError, CdpTabSession  # noqa: E402
from litman.archive import zh_pinyin  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.migration import cross_library as migration  # noqa: E402
from litman.portable import (  # noqa: E402
    UI_STATE_MAX_BYTES,
    UI_STATE_MAX_DEPTH,
    UI_STATE_MAX_KEYS,
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
    normalize_ui_state,
    save_config,
)
from litman.server import library_plan_api  # noqa: E402
from litman.server.app import UI_SETTING_KEYS, create_app  # noqa: E402
from litman.server.auth import AccessGuard  # noqa: E402
from litman.server.library_shared import ROOT  # noqa: E402
from litman.server.stage3_bridge import (  # noqa: E402
    STAGE3,
    _cnki_stage3_pause,
    _cnki_stage3_status,
    _cnki_stage3_stop,
)

TOKEN_HEADER = "X-Litman-Token"

#: 一个绝不可能出现在宿主环境里的变量名，保证"没配"这条分支可复现。
ABSENT_ENV = "LITMAN_W42A_ABSENT_SECRET"
PRESENT_ENV = "LITMAN_W42A_RPC_SECRET"
SECRET_VALUE = "w42a-secret-value-do-not-leak"


# --------------------------------------------------------------------------- #
# Q1：环境变量实时只读回退
# --------------------------------------------------------------------------- #
class EnvLookupTests(unittest.TestCase):
    def test_environ_wins_and_registry_is_never_consulted(self):
        # 显式设空串也必须赢：这是"测试完全不依赖开发机注册表"的唯一手段。
        with mock.patch.dict(os.environ, {PRESENT_ENV: ""}):
            with mock.patch.object(env_lookup, "_from_registry") as registry:
                self.assertEqual(env_lookup.read_env_var(PRESENT_ENV), "")
                registry.assert_not_called()

    def test_environ_value_is_stripped(self):
        with mock.patch.dict(os.environ, {PRESENT_ENV: "  abc  "}):
            with mock.patch.object(env_lookup, "_from_registry") as registry:
                self.assertEqual(env_lookup.read_env_var(PRESENT_ENV), "abc")
                registry.assert_not_called()

    def test_windows_falls_back_to_the_registry(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ABSENT_ENV, None)
            with mock.patch.object(env_lookup.sys, "platform", "win32"):
                with mock.patch.object(env_lookup, "_from_registry",
                                       return_value="from-registry") as registry:
                    self.assertEqual(env_lookup.read_env_var(ABSENT_ENV), "from-registry")
                    registry.assert_called_once_with(ABSENT_ENV)

    def test_other_platforms_never_touch_the_registry(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ABSENT_ENV, None)
            with mock.patch.object(env_lookup.sys, "platform", "linux"):
                with mock.patch.object(env_lookup, "_from_registry") as registry:
                    self.assertEqual(env_lookup.read_env_var(ABSENT_ENV), "")
                    registry.assert_not_called()

    def test_blank_name_is_not_a_lookup(self):
        with mock.patch.object(env_lookup, "_from_registry") as registry:
            self.assertEqual(env_lookup.read_env_var("   "), "")
            registry.assert_not_called()

    def test_env_var_state_is_two_booleans_never_a_value(self):
        with mock.patch.dict(os.environ, {PRESENT_ENV: SECRET_VALUE}):
            self.assertEqual(env_lookup.env_var_state(PRESENT_ENV), (True, True))
            self.assertNotIn(SECRET_VALUE, repr(env_lookup.env_var_state(PRESENT_ENV)))
        with mock.patch.dict(os.environ, {PRESENT_ENV: ""}):
            self.assertEqual(env_lookup.env_var_state(PRESENT_ENV), (True, False))
        self.assertEqual(env_lookup.env_var_state(""), (False, False))


class _AuthRejectHandler(BaseHTTPRequestHandler):
    """假 Motrix：开了 RPC 密钥但没带对 token 时的那个 400 + code 1。"""

    payload = {"jsonrpc": "2.0", "id": "litman",
               "error": {"code": 1, "message": "Unauthorized"}}

    def do_POST(self):  # noqa: N802 - http.server 的命名
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        body = json.dumps(self.payload).encode("utf-8")
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):  # 删掉 stderr 噪声
        return


class DownloaderAuthTests(unittest.TestCase):
    """鉴权失败必须落 ``E_DOWNLOADER_AUTH``，且响应里不许出现密钥值。"""

    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _AuthRejectHandler)
        self.server.daemon_threads = True
        self.thread = __import__("threading").Thread(
            target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.endpoint = "http://127.0.0.1:%d/jsonrpc" % self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _entry(self, **kwargs):
        entry = {"id": "motrix", "kind": "aria2_rpc", "endpoint": self.endpoint}
        entry.update(kwargs)
        return entry

    def test_auth_predicate_matrix(self):
        auth = downloaders._rpc_error_is_auth
        self.assertTrue(auth(401, {}))
        self.assertTrue(auth(400, {"error": {"message": "Unauthorized"}}))
        self.assertTrue(auth(400, {"error": {"code": 1}}))
        self.assertFalse(auth(400, {"error": {"code": 9, "message": "bad request"}}))
        self.assertFalse(auth(500, {"error": {"message": "Unauthorized"}}))
        self.assertFalse(auth(400, {}))

    def test_three_hints_are_distinct_and_only_name_the_variable(self):
        hints = {downloaders._auth_hint("", False),
                 downloaders._auth_hint("MOTRIX_RPC_SECRET", False),
                 downloaders._auth_hint("MOTRIX_RPC_SECRET", True)}
        self.assertEqual(len(hints), 3)
        self.assertIn("MOTRIX_RPC_SECRET", downloaders._auth_hint("MOTRIX_RPC_SECRET", False))
        self.assertIn("MOTRIX_RPC_SECRET", downloaders._auth_hint("MOTRIX_RPC_SECRET", True))

    def test_missing_env_variable_reports_auth_without_leaking_the_value(self):
        with mock.patch.dict(os.environ, {PRESENT_ENV: SECRET_VALUE}):
            body = downloaders.test_downloader(self._entry(rpc_secret_env=PRESENT_ENV))
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "E_DOWNLOADER_AUTH")
        self.assertTrue(body["secret_env_configured"])
        self.assertTrue(body["secret_env_present"])
        self.assertIn(PRESENT_ENV, body["detail"])
        # 铁律：密钥值不进 detail，也不进整个响应。
        self.assertNotIn(SECRET_VALUE, json.dumps(body, ensure_ascii=False))

    def test_configured_but_unreadable_variable_gets_the_second_hint(self):
        with mock.patch.dict(os.environ, {PRESENT_ENV: ""}):
            body = downloaders.test_downloader(self._entry(rpc_secret_env=PRESENT_ENV))
        self.assertEqual(body["error"], "E_DOWNLOADER_AUTH")
        self.assertTrue(body["secret_env_configured"])
        self.assertFalse(body["secret_env_present"])
        self.assertIn("未读到环境变量", body["detail"])

    def test_no_env_name_points_back_to_the_settings_page(self):
        body = downloaders.test_downloader(self._entry())
        self.assertEqual(body["error"], "E_DOWNLOADER_AUTH")
        self.assertFalse(body["secret_env_configured"])
        self.assertEqual(body["detail"], downloaders.AUTH_HINT_NO_ENV_NAME)

    def test_annas_key_goes_through_the_same_lookup(self):
        with mock.patch.dict(os.environ, {shadow_annas.ANNAS_SECRET_KEY_ENV: " k1 "}):
            self.assertEqual(shadow_annas.secret_key_from_env(), "k1")
            # 注入 environ 的调用方仍然只读自己那份字典，绝不偷看宿主环境。
            self.assertEqual(shadow_annas.secret_key_from_env({}), "")


# --------------------------------------------------------------------------- #
# Q2：知网 CDP 引擎
# --------------------------------------------------------------------------- #
class _FakeRenderSession:
    """只回答"页面渲染到什么程度"的假会话。"""

    def __init__(self, *, diag=None, rows=None, buttons=None, overlays=0):
        self._diag = dict(diag or {})
        self._rows = list(rows or [])
        self._buttons = dict(buttons or {})
        self._overlays = overlays
        self.diagnostics = 0

    async def eval_js(self, expression, **_kwargs):
        text = str(expression or "")
        if "LM_CNKI_DIAG" in text:
            self.diagnostics += 1
            if self._overlays and self.diagnostics <= self._overlays:
                return {"has_visible_overlay": True, "overlay_kind": "captcha",
                        "overlay_text": "请拖动滑块"}
            return dict(self._diag)
        if "LM_CNKI_ROWS" in text:
            return list(self._rows)
        if "LM_CNKI_BUTTONS" in text:
            return dict(self._buttons)
        return None


class _FakeNavSession:
    """记录导航去处的假会话——用来看"详情 URL 到底有没有被用上"。"""

    def __init__(self, *, rows=None, buttons=None, has_rows=False):
        self.navigations: list = []
        self._rows = list(rows or [])
        self._buttons = dict(buttons or {})
        self._has_rows = bool(has_rows)

    async def navigate(self, url, **_kwargs):
        self.navigations.append(str(url))
        return {"frameId": "F1"}

    async def eval_js(self, expression, **_kwargs):
        text = str(expression or "")
        if "LM_CNKI_DIAG" in text:
            return {"has_result_rows": self._has_rows}
        if "LM_CNKI_ROWS" in text:
            return list(self._rows)
        if "LM_CNKI_BUTTONS" in text:
            return dict(self._buttons)
        return None

    async def set_download_behavior(self, *_args, **_kwargs):
        return None


class CnkiRenderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.sleeps = 0
        self.manager = self._manager()

    def tearDown(self):
        self._tmp.cleanup()

    def _manager(self):
        async def fake_sleep(_seconds):
            self.sleeps += 1

        return cnki.CnkiStage3Manager(self.root, config=PortableConfig(),
                                      sleep_fn=fake_sleep, port=9333)

    async def test_rows_that_appear_later_are_picked_up_without_a_wait(self):
        session = _FakeRenderSession(rows=[{"title": "题目", "url": "https://kns.cnki.net/x"}])
        payload, why = await self.manager._wait_for_render(session, "search")
        self.assertEqual(why, "")
        self.assertEqual(self.sleeps, 0)

    async def test_detail_buttons_are_read_from_the_dom_not_from_a_static_load(self):
        session = _FakeRenderSession(buttons={"pdf": {"id": "pdfDown"}, "caj": None})
        payload, why = await self.manager._wait_for_render(session, "detail")
        self.assertEqual(why, "")
        self.assertEqual(payload["pdf"]["id"], "pdfDown")

    async def test_polling_gives_up_after_the_round_budget(self):
        session = _FakeRenderSession()
        _payload, why = await self.manager._wait_for_render(session, "search")
        self.assertEqual(why, "timeout")
        # 每轮一次 ``RENDER_POLL`` 的等待，而每个等待又被切成 0.1 秒的片：
        # 所以"睡了几次"是 3 倍轮数，判超时看的却是轮数。
        rounds = int(cnki.RENDER_TIMEOUT / cnki.RENDER_POLL)
        self.assertGreaterEqual(self.sleeps, rounds * 2)
        self.assertLessEqual(self.sleeps, (rounds + 2) * 3)

    async def test_fake_sleep_keeps_the_budget_round_based_not_wall_clock(self):
        # 60 轮假 sleep 的总耗时必须是毫秒级：判超时用的是轮数，不是 monotonic()。
        started = time.monotonic()
        await self.manager._wait_for_render(_FakeRenderSession(), "detail")
        self.assertLess(time.monotonic() - started, 2.0)

    async def test_stop_and_pause_abort_before_the_next_probe(self):
        session = _FakeRenderSession()
        self.manager._stop_requested = True
        self.assertEqual(await self.manager._wait_for_render(session, "detail"),
                         ({}, "stop"))
        self.manager._stop_requested = False
        self.manager._user_paused = True
        self.assertEqual(await self.manager._wait_for_render(session, "search"),
                         ({}, "pause"))
        self.assertEqual(session.diagnostics, 0)

    async def test_visible_overlay_needs_a_human_and_is_never_clicked(self):
        session = _FakeRenderSession(overlays=1)
        payload, why = await self.manager._wait_for_render(session, "detail")
        self.assertEqual(why, "need_human")
        self.assertTrue(payload["has_visible_overlay"])

    async def test_detail_url_from_the_stage3_item_is_used_directly(self):
        url = "https://kns.cnki.net/kcms2/article/abstract?v=W42A"
        session = _FakeNavSession()
        self.manager._run_dir = self.root / "run"
        item = {"job_item_id": 7, "work_key": "cnki:W42A", "title": "深度学习",
                "source_url": url}
        outcome = await self.manager._process(session, item)
        self.assertEqual(session.navigations, [url])
        # 详情页没有 PDF 按钮 → 这条失败，但导航确实只去了详情页，没去检索页。
        self.assertEqual(outcome, "failed")
        self.assertEqual(self.manager._results[0]["error_code"], "E_CNKI_NO_PDF_BUTTON")

    async def test_item_without_a_detail_url_falls_back_to_the_search_page(self):
        session = _FakeNavSession(has_rows=True)
        self.manager._run_dir = self.root / "run"
        item = {"job_item_id": 8, "work_key": "cnki:W42B", "title": "教学设计研究"}
        outcome = await self.manager._process(session, item)
        self.assertEqual(len(session.navigations), 1)
        self.assertIn("kns.cnki.net", session.navigations[0])
        # 检索页没有匹配行 → 这条落 FAILED，但走的是"检索兜底"这条正路。
        self.assertEqual(outcome, "failed")
        self.assertEqual(self.manager._results[0]["error_code"], "E_CNKI_NO_DETAIL_URL")

    async def test_stop_interrupts_a_long_wait_in_well_under_a_second(self):
        # 这里必须用真的会 yield 的 sleep：假 sleep 不交还控制权，等待会在
        # 一个同步块里直接跑完，那样"秒断"就测不出来了。
        async def slow_sleep(_seconds):
            await asyncio.sleep(0.005)

        manager = cnki.CnkiStage3Manager(self.root, config=PortableConfig(),
                                         sleep_fn=slow_sleep, port=9333)
        started = time.monotonic()
        waiter = asyncio.create_task(manager._interruptible_sleep(45.0))
        await asyncio.sleep(0.05)
        stopped_at = time.monotonic()
        snap = await manager.stop()
        outcome = await waiter
        elapsed = time.monotonic() - stopped_at
        self.assertEqual(outcome, "stop")
        self.assertEqual(snap["state"], cnki.STATE_STOPPED)
        self.assertLess(elapsed, 0.5)
        # 45 秒的等待如果按真时长跑，这个断言会差三个数量级。
        self.assertLess(time.monotonic() - started, 1.0)

    async def test_pause_marks_paused_and_resume_goes_back_to_running(self):
        self.manager.state = cnki.STATE_RUNNING
        snap = await self.manager.pause()
        self.assertEqual(snap["state"], cnki.STATE_USER_PAUSED)
        self.assertEqual(snap["current_step"], cnki.STEP_PAUSED)
        self.assertFalse(snap["can_pause"])
        self.assertTrue(snap["can_resume"])
        self.assertTrue(snap["can_stop"])
        with self.assertRaises(cnki.CnkiError) as caught:
            await self.manager.pause()
        self.assertEqual(caught.exception.code, "E_CNKI_NOT_RUNNING")
        # resume 会起协程；测试里把它换成"只关掉、不执行"，避免真的去连 Chrome。
        with mock.patch.object(self.manager, "_spawn",
                               side_effect=lambda coro: coro.close()):
            snap = await self.manager.resume()
        self.assertEqual(snap["state"], cnki.STATE_RUNNING)
        self.assertFalse(self.manager._user_paused)

    async def test_snapshot_exposes_the_step_machine_and_per_item_aliases(self):
        self.manager.state = cnki.STATE_RUNNING
        self.manager._step = cnki.STEP_WAITING_DOWNLOAD
        self.manager._results = [{"job_item_id": 3, "work_key": "cnki:W42C",
                                  "title": "题名", "status": "ARCHIVED",
                                  "error_code": "", "archived_rel_path": "a/b.pdf"}]
        snap = self.manager.snapshot()
        self.assertEqual(snap["current_step"], cnki.STEP_WAITING_DOWNLOAD)
        self.assertTrue(snap["can_pause"])
        self.assertFalse(snap["can_resume"])
        item = snap["items"][0]
        self.assertEqual(item["item_id"], 3)
        self.assertEqual(item["status_key"], "archived")
        self.assertEqual(item["pdf_path"], "a/b.pdf")
        self.assertEqual(item["status"], "ARCHIVED")  # 老键一个没改

    async def test_user_pause_and_need_human_are_distinguishable_per_item(self):
        entry = {"job_item_id": 3, "status": "PAUSED", "archived_rel_path": ""}
        self.assertEqual(cnki._item_result_view(entry, user_paused=True)["status_key"],
                         "paused")
        self.assertEqual(cnki._item_result_view(entry)["status_key"],
                         "paused_need_human")


class _FakeSend:
    """记录 CDP 方法调用顺序，并可按方法注入失败。"""

    def __init__(self, fail_browser: bool = False):
        self.calls: list = []
        self.fail_browser = fail_browser

    async def __call__(self, method, params=None, **_kwargs):
        self.calls.append((method, dict(params or {})))
        if self.fail_browser and method == "Browser.setDownloadBehavior":
            raise CdpError("E_CDP_PROTOCOL", "'Browser.setDownloadBehavior' wasn't found")
        return {}


class DownloadBehaviorTests(unittest.IsolatedAsyncioTestCase):
    """``set_download_behavior`` 长在 tab 会话上，所以用会话对象来验。"""

    def _session(self):
        session = CdpTabSession("ws://127.0.0.1:9333/devtools/page/W42A")
        return session

    async def test_browser_level_command_is_preferred(self):
        session = self._session()
        send = _FakeSend()
        session.send = send  # 实例属性遮蔽真实 send：这里只验证命令本身
        with tempfile.TemporaryDirectory() as tmp:
            await session.set_download_behavior(tmp)
        self.assertEqual([call[0] for call in send.calls], ["Browser.setDownloadBehavior"])
        params = send.calls[0][1]
        self.assertEqual(params["behavior"], "allow")
        self.assertTrue(params["eventsEnabled"])
        self.assertEqual(Path(params["downloadPath"]), Path(tmp))

    async def test_old_browsers_fall_back_to_the_page_scoped_command(self):
        session = self._session()
        send = _FakeSend(fail_browser=True)
        session.send = send
        with tempfile.TemporaryDirectory() as tmp:
            await session.set_download_behavior(tmp)
        self.assertEqual([call[0] for call in send.calls],
                         ["Browser.setDownloadBehavior", "Page.setDownloadBehavior"])
        self.assertEqual(send.calls[1][1]["behavior"], "allow")

    async def test_a_non_protocol_error_is_raised_not_swallowed(self):
        session = self._session()

        async def boom(method, params=None, **_kwargs):
            raise CdpError("E_CDP_CLOSED", "socket gone")

        session.send = boom
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(CdpError) as caught:
                await session.set_download_behavior(tmp)
        self.assertEqual(caught.exception.code, "E_CDP_CLOSED")


class CnkiPauseRouteTests(unittest.IsolatedAsyncioTestCase):
    """三件路由：``pause`` 新加，``stop``/``status`` 回归一遍新字段。"""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.manager = cnki.CnkiStage3Manager(self.root, config=PortableConfig(),
                                              port=9333)
        bridge = SimpleNamespace(root=self.root, cnki_stage3=self.manager)
        app = web.Application()
        app[STAGE3] = bridge
        app.router.add_post("/api/stage3/cnki/pause", _cnki_stage3_pause)
        app.router.add_post("/api/stage3/cnki/stop", _cnki_stage3_stop)
        app.router.add_get("/api/stage3/cnki/status", _cnki_stage3_status)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        self._tmp.cleanup()

    async def _post(self, path):
        response = await self.client.post(path, json={})
        return response.status, await response.json()

    async def test_pause_route_moves_a_running_task_into_paused(self):
        self.manager.state = cnki.STATE_RUNNING
        status, body = await self._post("/api/stage3/cnki/pause")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"]["state"], "PAUSED")
        self.assertEqual(body["status"]["current_step"], "paused")

    async def test_pause_route_refuses_when_nothing_is_running(self):
        status, body = await self._post("/api/stage3/cnki/pause")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_CNKI_NOT_RUNNING")

    async def test_stop_route_and_status_route_agree_on_the_new_fields(self):
        self.manager.state = cnki.STATE_RUNNING
        status, body = await self._post("/api/stage3/cnki/stop")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"]["state"], "STOPPED")
        response = await self.client.get("/api/stage3/cnki/status")
        snapshot = await response.json()
        for key in ("current_step", "can_pause", "can_resume", "can_stop", "items"):
            self.assertIn(key, snapshot)
        self.assertEqual(snapshot["current_step"], "stopped")


# --------------------------------------------------------------------------- #
# Q3：跨库迁移（ADR-0003）
# --------------------------------------------------------------------------- #
class _MigrationCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.root = self.base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        self.lib_a = self.base / "lib-a"
        self.lib_b = self.base / "lib-b"
        self.lib_a.mkdir()
        self.lib_b.mkdir()
        self.db = Database(self.root)
        self.db.register_library("lib-a", "甲库", str(self.lib_a))
        self.db.register_library("lib-b", "乙库", str(self.lib_b))

    def tearDown(self):
        try:
            self.db.close()
        finally:
            self._tmp.cleanup()

    def _work_with_file(self, doi: str, payload: bytes, rel_path: str) -> tuple:
        work_id = self.db.upsert_work(doi=doi, title="Paper %s" % doi)
        target = self.lib_a / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        file_id = self.db.upsert_file(
            library_id="lib-a", rel_path=rel_path, size_bytes=len(payload),
            sha256=hashlib.sha256(payload).hexdigest())
        self.db.link_work_file(work_id, file_id, "lib-a", is_primary=True)
        return work_id, file_id


class MigrationPlanTests(_MigrationCase):
    def test_plan_is_read_only(self):
        rel = "10.1000/plan-only.pdf"
        self._work_with_file("10.1000/plan-only", b"%PDF-1.7 plan", rel)
        plan = migration.plan_migration(self.db, self.paths, target_library_id="lib-b",
                                        work_keys=["10.1000/plan-only"])
        self.assertEqual(plan["kind"], "migrate")
        self.assertEqual(plan["movable_works"], 1)
        self.assertEqual(plan["skipped_works"], 0)
        self.assertEqual(plan["total_files"], 1)
        self.assertEqual(plan["total_bytes"], len(b"%PDF-1.7 plan"))
        self.assertTrue((self.lib_a / rel).is_file())
        self.assertFalse((self.lib_b / rel).exists())
        self.assertTrue((self.paths.temp / "ui_plans"
                         / ("migrate-%s.json" % plan["plan_id"])).is_file())
        self.assertEqual(plan["plan_sha256"], migration._digest(plan))

    def test_an_identical_target_file_is_skipped_not_overwritten(self):
        rel = "10.1000/same.pdf"
        payload = b"%PDF-1.7 identical"
        self._work_with_file("10.1000/same", payload, rel)
        target = self.lib_b / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        plan = migration.plan_migration(self.db, self.paths, target_library_id="lib-b",
                                        work_keys=["10.1000/same"])
        self.assertEqual(plan["movable_works"], 0)
        self.assertEqual(plan["skipped_works"], 1)
        action = plan["actions"][0]
        self.assertEqual(action["action_type"], "skip")
        self.assertEqual(action["reason"], "E_TARGET_IDENTICAL")
        self.assertEqual([warn["code"] for warn in plan["warnings"]],
                         ["E_TARGET_IDENTICAL"])

    def test_a_name_collision_gets_a_dup_suffix(self):
        rel = "10.1000/dup.pdf"
        self._work_with_file("10.1000/dup", b"%PDF-1.7 mine", rel)
        target = self.lib_b / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.7 someone else")
        plan = migration.plan_migration(self.db, self.paths, target_library_id="lib-b",
                                        work_keys=["10.1000/dup"])
        files = plan["actions"][0]["files"]
        self.assertEqual(files[0]["action_type"], "move")
        self.assertEqual(files[0]["dst_rel"], "10.1000/dup_dup1.pdf")

    def test_unknown_keys_and_unknown_library_are_reported_precisely(self):
        with self.assertRaises(migration.CrossLibraryError) as caught:
            migration.plan_migration(self.db, self.paths, target_library_id="lib-zzz",
                                     work_keys=["10.1000/x"])
        self.assertEqual(caught.exception.code, "E_LIBRARY_MISSING")
        plan = migration.plan_migration(self.db, self.paths, target_library_id="lib-b",
                                        work_keys=["10.1000/nope"])
        self.assertEqual(plan["skipped_works"], 1)
        self.assertEqual(plan["actions"][0]["reason"], "E_WORK_NOT_FOUND")
        with self.assertRaises(migration.CrossLibraryError) as caught:
            migration.plan_migration(self.db, self.paths, target_library_id="lib-b")
        self.assertEqual(caught.exception.code, "E_PLAN_EMPTY")


class MigrationExecuteTests(_MigrationCase):
    def _plan(self, doi: str, rel: str, payload: bytes) -> dict:
        self._work_with_file(doi, payload, rel)
        return migration.plan_migration(self.db, self.paths, target_library_id="lib-b",
                                        work_keys=[doi])

    def test_approval_gate_is_not_a_suggestion(self):
        plan = self._plan("10.1000/gate", "10.1000/gate.pdf", b"%PDF-1.7 gate")
        with self.assertRaises(migration.CrossLibraryError) as caught:
            migration.execute_migration(self.db, self.paths, plan_id=plan["plan_id"])
        self.assertEqual(caught.exception.code, "E_APPROVAL_REQUIRED")
        # 一个字节都没动：源文件还在原处，计划文件也还在（没被消费掉）。
        self.assertTrue((self.lib_a / "10.1000/gate.pdf").is_file())
        self.assertTrue((self.paths.temp / "ui_plans"
                         / ("migrate-%s.json" % plan["plan_id"])).is_file())

    def test_execute_moves_the_file_and_updates_ownership(self):
        rel = "10.1000/move-ok.pdf"
        plan = self._plan("10.1000/move-ok", rel, b"%PDF-1.7 move")
        result = migration.execute_migration(self.db, self.paths,
                                             plan_id=plan["plan_id"], approved=True,
                                             plan_sha256=plan["plan_sha256"])
        self.assertTrue(result["ok"])
        self.assertEqual(result["migrated_works"], 1)
        self.assertEqual(result["migrated_files"], 1)
        self.assertFalse((self.lib_a / rel).exists())
        self.assertTrue((self.lib_b / rel).is_file())
        rows = self.db.list_library_files("lib-b")
        self.assertEqual([row["rel_path"] for row in rows], [rel])
        self.assertEqual(self.db.list_library_files("lib-a"), [])
        # 计划被消费一次：再执行同一份必须报"计划不在了"。
        with self.assertRaises(migration.CrossLibraryError) as caught:
            migration.execute_migration(self.db, self.paths,
                                        plan_id=plan["plan_id"], approved=True)
        self.assertEqual(caught.exception.code, "E_PLAN_MISSING")

    def test_a_tampered_plan_is_refused_before_any_move(self):
        rel = "10.1000/tamper.pdf"
        plan = self._plan("10.1000/tamper", rel, b"%PDF-1.7 tamper")
        path = self.paths.temp / "ui_plans" / ("migrate-%s.json" % plan["plan_id"])
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload["actions"][0]["files"][0]["dst_rel"] = "10.1000/elsewhere.pdf"
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(migration.CrossLibraryError) as caught:
            migration.execute_migration(self.db, self.paths,
                                        plan_id=plan["plan_id"], approved=True)
        self.assertEqual(caught.exception.code, "E_PLAN_TAMPERED")
        self.assertTrue((self.lib_a / rel).is_file())

    def test_a_destination_outside_the_target_root_is_a_path_escape(self):
        rel = "10.1000/escape.pdf"
        plan = self._plan("10.1000/escape", rel, b"%PDF-1.7 escape")
        path = self.paths.temp / "ui_plans" / ("migrate-%s.json" % plan["plan_id"])
        payload = json.loads(path.read_text(encoding="utf-8"))
        outside = self.base / "outside" / "escape.pdf"
        payload["actions"][0]["files"][0]["dst_rel"] = str(outside)
        payload["actions"][0]["files"][0]["dst_path"] = str(outside)
        payload["plan_sha256"] = migration._digest(payload)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(migration.CrossLibraryError) as caught:
            migration.execute_migration(self.db, self.paths,
                                        plan_id=plan["plan_id"], approved=True)
        self.assertEqual(caught.exception.code, "E_PATH_ESCAPE")
        self.assertFalse(outside.exists())
        self.assertTrue((self.lib_a / rel).is_file())

    def test_rollback_puts_a_moved_file_back(self):
        src = self.lib_a / "10.1000/rb.pdf"
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"%PDF-1.7 rollback")
        dst = self.lib_b / "10.1000/rb.pdf"
        migration._move_file(src, dst)
        self.assertFalse(src.exists())
        failures = migration._rollback([migration._Move(src, dst)])
        self.assertEqual(failures, [])
        self.assertTrue(src.is_file())
        self.assertFalse(dst.exists())


class MigrationRouteTests(_MigrationCase):
    async def asyncSetUp(self):
        app = web.Application()
        app[ROOT] = self.root
        app.router.add_post("/api/library/migrate/plan", library_plan_api._migrate_plan)
        app.router.add_post("/api/library/migrate/execute",
                            library_plan_api._migrate_execute)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def _post(self, path, payload):
        response = await self.client.post(path, json=payload)
        return response.status, await response.json()

    def _seed_then_release_db(self) -> None:
        self._work_with_file("10.1000/api", b"%PDF-1.7 api", "10.1000/api.pdf")
        # 请求处理会自己开短连接；测试持有的这个连接必须先放锁。
        self.db.close()

    async def test_plan_route_returns_a_read_only_plan(self):
        self._seed_then_release_db()
        status, body = await self._post("/api/library/migrate/plan",
                                        {"target_library_id": "lib-b",
                                         "work_keys": ["10.1000/api"]})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["movable_works"], 1)
        self.assertTrue((self.lib_a / "10.1000/api.pdf").is_file())

    async def test_execute_route_requires_the_approval_flag(self):
        self._seed_then_release_db()
        _status, plan = await self._post("/api/library/migrate/plan",
                                         {"target_library_id": "lib-b",
                                          "work_keys": ["10.1000/api"]})
        status, body = await self._post("/api/library/migrate/execute",
                                        {"plan_id": plan["plan_id"]})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_APPROVAL_REQUIRED")
        self.assertTrue((self.lib_a / "10.1000/api.pdf").is_file())

        status, body = await self._post("/api/library/migrate/execute",
                                        {"plan_id": plan["plan_id"], "approved": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["migrated_files"], 1)
        self.assertTrue((self.lib_b / "10.1000/api.pdf").is_file())

    async def test_execute_route_maps_a_missing_plan_to_404(self):
        self._seed_then_release_db()
        status, body = await self._post("/api/library/migrate/execute",
                                        {"plan_id": "deadbeefdeadbeef", "approved": True})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_PLAN_MISSING")


# --------------------------------------------------------------------------- #
# Q4：界面状态持久化
# --------------------------------------------------------------------------- #
class UiStateNormalizeTests(unittest.TestCase):
    def test_a_reasonable_layout_survives_a_round_trip(self):
        value = {"discover": {"panels": [0.4, 0.6], "density": "compact"}}
        cleaned = normalize_ui_state(value, code="E_X", name="ui_page_layouts")
        self.assertEqual(cleaned, value)
        self.assertIsNot(cleaned, value)  # 深拷贝，调用方改原对象不影响结果

    def test_too_many_keys_is_refused(self):
        value = {("k%d" % index): index for index in range(UI_STATE_MAX_KEYS + 1)}
        with self.assertRaises(PortableError) as caught:
            normalize_ui_state(value, code="E_CONFIG_UI_PAGE_LAYOUTS",
                               name="ui_page_layouts")
        self.assertEqual(caught.exception.code, "E_CONFIG_UI_PAGE_LAYOUTS")

    def test_too_deep_is_refused(self):
        value: dict = {"leaf": 1}
        for _depth in range(UI_STATE_MAX_DEPTH + 2):
            value = {"n": value}
        with self.assertRaises(PortableError):
            normalize_ui_state(value, code="E_X", name="ui_page_layouts")

    def test_too_large_is_refused(self):
        value = {"blob": "x" * (UI_STATE_MAX_BYTES + 1)}
        with self.assertRaises(PortableError) as caught:
            normalize_ui_state(value, code="E_X", name="ui_page_layouts")
        self.assertEqual(caught.exception.code, "E_X")

    def test_a_credential_shaped_key_is_refused(self):
        with self.assertRaises(PortableError) as caught:
            normalize_ui_state({"api_secret": "abc"}, code="E_X", name="ui_page_layouts")
        self.assertEqual(caught.exception.code, "E_SECRET_FIELD")

    def test_non_json_values_are_refused_not_coerced(self):
        with self.assertRaises(PortableError):
            normalize_ui_state({"weird": {1, 2, 3}}, code="E_X", name="ui_page_layouts")


class UiStateConfigTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.root.mkdir(exist_ok=True)
        self.paths = init_portable_root(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_save_and_load_keep_both_dicts(self):
        config = PortableConfig(
            ui_page_layouts={"discover": {"cols": 3}},
            ui_terminal_sizes={"term-1": {"cols": 120, "rows": 30}})
        save_config(self.paths, config)
        loaded = load_config(self.paths)
        self.assertEqual(loaded.ui_page_layouts, {"discover": {"cols": 3}})
        self.assertEqual(loaded.ui_terminal_sizes,
                         {"term-1": {"cols": 120, "rows": 30}})
        self.assertIn("ui_page_layouts", config.to_dict())
        self.assertIn("ui_terminal_sizes", config.to_dict())

    def test_an_old_settings_file_without_them_still_loads(self):
        data = PortableConfig().to_dict()
        data.pop("ui_page_layouts", None)
        data.pop("ui_terminal_sizes", None)
        restored = PortableConfig.from_dict(data)
        self.assertEqual(restored.ui_page_layouts, {})
        self.assertEqual(restored.ui_terminal_sizes, {})

    def test_a_corrupt_value_falls_back_to_empty_instead_of_blocking_startup(self):
        data = PortableConfig().to_dict()
        data["ui_page_layouts"] = {"k%d" % index: index
                                   for index in range(UI_STATE_MAX_KEYS + 5)}
        restored = PortableConfig.from_dict(data)
        self.assertEqual(restored.ui_page_layouts, {})

    def test_validate_refuses_a_bad_value_written_after_construction(self):
        config = PortableConfig()
        config.ui_terminal_sizes = {"s": {1, 2}}
        with self.assertRaises(PortableError) as caught:
            config.validate()
        self.assertEqual(caught.exception.code, "E_CONFIG_UI_TERMINAL_SIZES")


class UiStateApiTests(unittest.IsolatedAsyncioTestCase):
    """GET/PATCH 往返：前端刷新后布局还在。"""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        webdir = base / "web"
        webdir.mkdir()
        (webdir / "index.html").write_text("<!doctype html><html></html>",
                                           encoding="utf-8")
        self.guard = AccessGuard()
        app = create_app(self.root, webdir, guard=self.guard,
                         grobid_probe=lambda: {"available": False, "detail": ""},
                         grobid_starter=lambda *a, **k: (_ for _ in ()).throw(
                             AssertionError("must not start grobid")),
                         which_fn=lambda name: None)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.guard.bind(self.client.server.port)

    async def asyncTearDown(self):
        await self.client.close()
        self._tmp.cleanup()

    async def _call(self, method, path, body=None):
        response = await self.client.request(
            method, path, json=body, headers={TOKEN_HEADER: self.guard.token})
        return response.status, await response.json()

    def test_both_keys_are_whitelisted(self):
        self.assertIn("ui_page_layouts", UI_SETTING_KEYS)
        self.assertIn("ui_terminal_sizes", UI_SETTING_KEYS)

    async def test_patch_persists_and_get_reads_back(self):
        status, body = await self._call("PATCH", "/api/settings/ui", {
            "ui_page_layouts": {"discover": {"sort": "year"}},
            "ui_terminal_sizes": {"term-1": {"cols": 100}},
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body["settings"]["ui_page_layouts"],
                         {"discover": {"sort": "year"}})
        saved = load_config(self.paths)
        self.assertEqual(saved.ui_terminal_sizes, {"term-1": {"cols": 100}})
        status, body = await self._call("GET", "/api/settings/ui")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["settings"]["ui_page_layouts"],
                         {"discover": {"sort": "year"}})

    async def test_patch_refuses_an_oversized_layout(self):
        too_many = {("k%d" % index): index for index in range(UI_STATE_MAX_KEYS + 1)}
        status, body = await self._call("PATCH", "/api/settings/ui",
                                        {"ui_page_layouts": too_many})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_CONFIG_UI_PAGE_LAYOUTS")
        self.assertEqual(load_config(self.paths).ui_page_layouts, {})


# --------------------------------------------------------------------------- #
# 实机取证修复（V4.3.1 hotfix）：userGesture 与跨切片 stable
# --------------------------------------------------------------------------- #
class EvalGestureTests(unittest.IsolatedAsyncioTestCase):
    """根因 1：``el.click()`` 少了 ``userGesture`` 会被弹窗拦截器静默吃掉。"""

    def _session(self):
        return CdpTabSession("ws://127.0.0.1:9333/devtools/page/GESTURE")

    async def _call(self, session, **kwargs):
        calls: list = []

        async def send(method, params=None, **_kwargs):
            calls.append((method, dict(params or {})))
            return {"result": {"type": "boolean", "value": True}}

        session.send = send
        value = await session.eval_js("el.click()", **kwargs)
        return value, calls

    async def test_user_gesture_reaches_runtime_evaluate(self):
        value, calls = await self._call(self._session(), await_promise=False,
                                        user_gesture=True)
        self.assertTrue(value)
        self.assertEqual(calls[0][0], "Runtime.evaluate")
        self.assertIs(calls[0][1]["userGesture"], True)
        self.assertIs(calls[0][1]["awaitPromise"], False)

    async def test_default_payload_keeps_the_old_shape(self):
        _value, calls = await self._call(self._session(), await_promise=False)
        params = calls[0][1]
        self.assertNotIn("userGesture", params)
        self.assertEqual(set(params), {"expression", "returnByValue", "awaitPromise"})


class _LateSession:
    """``_wait_for_pdf`` 用的替身：页面永远没有验证码，文件落盘交给真实实现判。"""

    async def eval_js(self, *_args, **_kwargs):
        return {}

    wait_for_new_pdf = CdpTabSession.wait_for_new_pdf


class WaitForNewPdfTests(unittest.IsolatedAsyncioTestCase):
    """根因 2：``stable`` 每次重建时，落盘的 PDF 永远等不到"两次采样一致"。"""

    def _session(self):
        return CdpTabSession("ws://127.0.0.1:9333/devtools/page/PDF")

    async def test_short_single_call_still_detects_a_finished_pdf(self):
        # 没给 stable + timeout=0.25 + poll_interval=0.25：旧实现第一次就撞 deadline。
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            target = directory / "item.pdf"
            target.write_bytes(b"%PDF-1.7 payload" * 512)
            started = time.monotonic()
            found = await self._session().wait_for_new_pdf(
                directory, set(), timeout=0.25, poll_interval=0.25)
            self.assertEqual(found, target)
            self.assertLess(time.monotonic() - started, 2.0)

    async def test_shared_stable_carries_across_the_slice_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            target = directory / "grow.pdf"
            target.write_bytes(b"%PDF-1.7 partial" * 64)
            # 还在写：有 .crdownload 兄弟的 PDF 一律不算完成。
            sibling = directory / (target.name + ".crdownload")
            sibling.write_bytes(b"")
            stable: dict = {}
            first = await self._session().wait_for_new_pdf(
                directory, set(), timeout=0.25, poll_interval=0.25, stable=stable)
            self.assertIsNone(first)
            sibling.unlink()
            second = await self._session().wait_for_new_pdf(
                directory, set(), timeout=0.25, poll_interval=0.25, stable=stable)
            self.assertEqual(second, target)

    async def test_manager_loop_returns_within_a_second_of_the_file_landing(self):
        """真正复现根因 2：文件在等待期间才落盘，必须秒级检出而不是 45 秒超时。"""
        manager = cnki.CnkiStage3Manager(Path(tempfile.gettempdir()),
                                         config=PortableConfig(), port=9333)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            target = directory / "late.pdf"

            async def _write_later():
                await asyncio.sleep(0.15)
                target.write_bytes(b"%PDF-1.7 late" * 256)

            started = time.monotonic()
            writer = asyncio.create_task(_write_later())
            pdf, why = await manager._wait_for_pdf(_LateSession(), directory, set(), "t")
            await writer
            self.assertEqual(why, "")
            self.assertEqual(pdf, target)
            self.assertLess(time.monotonic() - started, 3.0)


class _GestureSession:
    """新签名替身：认 ``user_gesture``，并记录点击时传了什么。"""

    def __init__(self):
        self.gestures: list = []
        self.buttons = {"pdf": {"id": "pdfDown", "cls": "", "text": "PDF下载",
                                "href": "https://bar.cnki.net/bar/download/order?id=1"},
                        "caj": None}

    async def navigate(self, _url, **_kwargs):
        return {}

    async def set_download_behavior(self, *_args, **_kwargs):
        return None

    async def eval_js(self, expression, *, await_promise=True, user_gesture=False):
        text = str(expression or "")
        if "LM_CNKI_DIAG" in text:
            return {}
        if "LM_CNKI_BUTTONS" in text:
            return dict(self.buttons)
        if "LM_CNKI_CLICK" in text:
            self.gestures.append(bool(user_gesture))
            return True
        return {}

    async def wait_for_new_pdf(self, _directory, _before, *, timeout=45.0,
                               poll_interval=0.25, stable=None):
        return None


class _LegacyGestureSession(_GestureSession):
    """旧签名替身：不认 ``user_gesture``，调它必须抛 ``TypeError``。"""

    def __init__(self):
        super().__init__()
        self.clicks = 0

    async def eval_js(self, expression, *, await_promise=True):
        text = str(expression or "")
        if "LM_CNKI_CLICK" in text:
            self.clicks += 1
            return True
        return await super().eval_js(text, await_promise=await_promise)


class ClickGestureTests(unittest.IsolatedAsyncioTestCase):
    """``_process`` 点下载按钮必须带 ``userGesture``，且老替身不许被弄坏。"""

    def _manager(self):
        return cnki.CnkiStage3Manager(Path(tempfile.gettempdir()),
                                      config=PortableConfig(), port=9333)

    def _item(self):
        return {"job_item_id": 11, "work_key": "cnki:HOTFIX", "title": "深度学习",
                "source_url": "https://kns.cnki.net/kcms2/article/abstract?v=FIX"}

    async def test_click_sends_user_gesture(self):
        manager = self._manager()
        session = _GestureSession()
        with tempfile.TemporaryDirectory() as tmp:
            manager._run_dir = Path(tmp) / "run"
            manager._run_dir.mkdir(parents=True)
            outcome = await manager._process(session, self._item())
        self.assertEqual(session.gestures, [True])
        self.assertEqual(outcome, "failed")  # 替身不落盘 → 下载超时，但点对了

    async def test_legacy_session_without_the_keyword_still_clicks(self):
        manager = self._manager()
        session = _LegacyGestureSession()
        with tempfile.TemporaryDirectory() as tmp:
            manager._run_dir = Path(tmp) / "run"
            manager._run_dir.mkdir(parents=True)
            outcome = await manager._process(session, self._item())
        self.assertEqual(session.clicks, 1)
        self.assertEqual(outcome, "failed")

    def test_button_js_prefers_a_visible_duplicate(self):
        source = cnki.JS_DOWNLOAD_BUTTONS
        self.assertIn("getBoundingClientRect", source)
        self.assertIn("box.width > 0 && box.height > 0", source)
        # 可见桶优先、隐藏桶兜底。
        self.assertIn("shown.pdf || hidden.pdf", source)
        click = cnki._click_js({"id": "pdfDown"})
        self.assertIn("getBoundingClientRect", click)
        self.assertIn("box.width > 0 && box.height > 0", click)
        # 先点可见的，全部都不可见才回退第一个匹配项。
        self.assertLess(click.index("if (visible(el))"), click.index("if (fallback)"))


class _FakeTargetsClient:
    """只回答 ``list_targets()`` 的假客户端。"""

    def __init__(self, targets):
        self._targets = list(targets)

    async def list_targets(self):
        return list(self._targets)


class _SilentSession:
    """页面无声：没有遮罩、也没有文件落盘（新标签页才是要观测的对象）。"""

    async def eval_js(self, *_args, **_kwargs):
        return {}

    async def wait_for_new_pdf(self, _directory, _before, *, timeout=45.0,
                               poll_interval=0.25, stable=None):
        return None


def _tab(tab_id, url, title="", kind="page"):
    return SimpleNamespace(id=tab_id, target_type=kind, url=url, title=title,
                           ws_url="ws://127.0.0.1:9333/devtools/page/" + tab_id)


class NewTabCaptchaTests(unittest.IsolatedAsyncioTestCase):
    """根因 3：拼图校验落在**新开的下载标签页**上，原详情页一声不吭。"""

    def _manager(self):
        return cnki.CnkiStage3Manager(Path(tempfile.gettempdir()),
                                      config=PortableConfig(), port=9333)

    async def test_a_verify_tab_reached_by_the_click_pauses_within_a_second(self):
        old = _tab("OLD", "https://kns.cnki.net/kcms2/article/abstract?v=W42A", "详情")
        verify = _tab("NEW", "https://bar.cnki.net/bar/verify/index.html?platform=nxgp",
                      "拼图校验-中国知网")
        client = _FakeTargetsClient([old, verify])
        manager = self._manager()
        with tempfile.TemporaryDirectory() as tmp:
            started = time.monotonic()
            pdf, why = await manager._wait_for_pdf(
                _SilentSession(), Path(tmp), set(), "深度学习",
                client=client, before_tab_ids={"OLD"})
            elapsed = time.monotonic() - started
        self.assertIsNone(pdf)
        self.assertEqual(why, "need_human")
        self.assertEqual(manager.state, cnki.STATE_PAUSED)
        self.assertEqual(manager.pause_reason, cnki.BLOCK_CAPTCHA)
        self.assertIn("拼图校验", manager.pause_detail)
        # 45 秒超时变成秒级提醒：这才是这条修复的全部意义。
        self.assertLess(elapsed, 1.0)

    async def test_old_or_foreign_tabs_never_trigger_a_false_pause(self):
        # 1) 点击前就存在的知网 verify 页（旧标签页）不算；2) 新开但非知网域名的
        #    verify 文档也不算——只认"点击后新出现的知网页"。
        stale = _tab("STALE", "https://bar.cnki.net/bar/verify/index.html", "拼图校验-中国知网")
        foreign = _tab("FOREIGN", "https://example.org/docs/verify", "verify notes")
        client = _FakeTargetsClient([stale, foreign])
        manager = self._manager()
        with tempfile.TemporaryDirectory() as tmp:
            pdf, why = await manager._wait_for_pdf(
                _SilentSession(), Path(tmp), set(), "深度学习",
                client=client, before_tab_ids={"STALE"})
        self.assertIsNone(pdf)
        self.assertEqual(why, "timeout")
        self.assertEqual(manager.state, cnki.STATE_IDLE)
        self.assertEqual(manager.pause_reason, "")


class ZhSurnameHotfixTests(unittest.TestCase):
    """实机归档：作者的「智」落出 ``智/`` 而不是 ``Zh/``——漏收姓氏的回归。"""

    def test_common_real_surnames_land_in_the_right_bucket(self):
        self.assertEqual(zh_pinyin.extract_zh_surname("智三"), ("智", "Zhi"))
        self.assertEqual(zh_pinyin.zh_surname_bucket("智三"), "Zh")
        self.assertEqual(zh_pinyin.zh_surname_bucket("晋三"), "Ji")
        self.assertEqual(zh_pinyin.zh_surname_bucket("漆三"), "Qi")
        # 复合姓优先于单姓：补了单姓「鲜」「呼」之后不能被抢读。
        self.assertEqual(zh_pinyin.extract_zh_surname("鲜于修"), ("鲜于", "Xianyu"))
        self.assertEqual(zh_pinyin.extract_zh_surname("呼延修"), ("呼延", "Huyan"))

    def test_the_single_table_has_no_duplicate_hanzi_keys(self):
        keys = []
        for line in zh_pinyin._SINGLE_TABLE.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1][:1].isupper() and not parts[0].startswith("#"):
                keys.append(parts[0])
        duplicated = sorted({key for key in keys if keys.count(key) > 1})
        self.assertEqual(duplicated, [], "单姓表重复键：%s" % duplicated)
        self.assertEqual(len(keys), len(zh_pinyin.SINGLE_SURNAMES))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
