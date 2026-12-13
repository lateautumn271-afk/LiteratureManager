"""V4.0 Wave 37A：知网确定性 CDP 引擎（原生 aiohttp，零 Playwright）。

这一波要证明的不是"能连上 Chrome"，而是四件更难的事：

1. **CDP 客户端本身是可靠的**：只连回环、拒绝 9222、在异步事件穿插的 WebSocket
   上按 ``id`` 对上回包、无论正常还是异常退出都不留 ``Unclosed client session``。
2. **配置是硬的**：知网节流间隔默认 3–6 秒，下限 2 秒、上限 60 秒，
   ``max < min`` 直接拒（否则 ``random.uniform`` 会在批次跑到一半时抛
   ``ValueError``），而旧 ``settings.json`` 没有这两个键时行为一点不变。
3. **遇到人机校验就停**：验证码 / 登录 / 限流 / 无权限四类信号一律识别成
   ``PAUSED_NEED_HUMAN`` 或 409，模块里没有任何"自动通过"的代码路径。
4. **三条链路真的能跑通**：抓取落库（可入队）、补查写回 SQLite、Stage-3 下 PDF
   之后走 ``import_manual_directory`` 归档到库目录且 ``job_items.state='SUCCESS'``；
   只有 CAJ 的条目记 ``CAJ_ONLY`` 且不阻塞后面的条目。

全程离线：本地起一个真实的 ``aiohttp`` Mock CDP 服务端（回环随机端口），
同时提供 ``/json`` 目标列表与 ``/devtools/page/<id>`` 的 WebSocket JSON-RPC；
``cdp_factory`` / ``sleep_fn`` / ``validator_backend`` 全部注入，没有一个真实
Chrome、没有一次真实等待、也没有一份真实 PDF。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp import ClientSession, WSMsgType, web  # noqa: E402

from litman.acquisition.cdp_client import (  # noqa: E402
    CdpClient,
    CdpError,
    CdpTabSession,
    check_endpoint,
)
from litman.acquisition.cnki_cdp import (  # noqa: E402
    BLOCK_CAPTCHA,
    BLOCK_LOGIN,
    BLOCK_PAYWALL,
    BLOCK_RATE_LIMIT,
    CnkiEnrichManager,
    CnkiError,
    CnkiStage3Manager,
    capture_cnki_tab,
    cnki_item_to_bib_record,
    detect_cnki_block_signal,
    is_cnki_candidate_item,
    parse_cnki_id_from_url,
    pick_cnki_match,
)
from litman.db import Database  # noqa: E402
from litman.discovery.bib_record import BibRecord  # noqa: E402
from litman.pipeline.discovery_store import DiscoverySessionStore  # noqa: E402
from litman.portable import (  # noqa: E402
    CNKI_DELAY_CEILING,
    CNKI_DELAY_FLOOR,
    DEFAULT_CNKI_DELAY_MAX,
    DEFAULT_CNKI_DELAY_MIN,
    PortableConfig,
    PortableError,
    init_portable_root,
    save_config,
)
from litman.server.app import start_server  # noqa: E402
from litman.server.pipeline_manager import PipelineManager  # noqa: E402
from litman.server.stage3_bridge import Stage3Bridge  # noqa: E402

TOKEN_HEADER = "X-Litman-Token"

TITLE = "深度学习在教学设计中的应用研究"
AUTHOR = "张三"
INSTITUTION = "北京师范大学"
YEAR = 2023
JOURNAL_TITLE = "人工智能赋能教育评价研究"
JOURNAL_AUTHOR = "李四"
JOURNAL = "教育研究"
JOURNAL_YEAR = 2024

DETAIL_URL = ("https://kns.cnki.net/kcms/detail/detail.aspx"
              "?dbcode=CDFD&dbname=CDFD2023&filename=1023123456.nh")
JOURNAL_URL = ("https://kns.cnki.net/kcms/detail/detail.aspx"
               "?dbcode=CJFD&dbname=CJFD2024&filename=JYYJ202401002")


async def _instant(_seconds: float = 0.0) -> None:
    """注入用：把"礼貌等待"变成零等待，测试因此可以在毫秒级跑完一批。"""
    return None


# --------------------------------------------------------------------------- #
# Mock CDP 服务端
# --------------------------------------------------------------------------- #
class MockCnkiPage:
    """一个"假知网页"：只回答本模块真正会问的那几个问题。

    JS 字符串在真实 Chrome 里执行，在测试里由这个对象按标记词分派——被验证的是
    Python 侧的流程与判据，不是 JS 的 DOM 选择器写得好不好看。
    """

    def __init__(self) -> None:
        self.url = "https://kns.cnki.net/kns8s/defaultresult/index?kw=%E6%B7%B1%E5%BA%A6"
        self.title = "中国知网-检索结果"
        self.row_pages: list = []
        self.page_index = 0
        self.detail_by_url: dict = {}
        self.block_text = ""
        self.block_after_click = False
        self.buttons_by_url: dict = {}
        self.default_buttons = {
            "pdf": {"id": "pdfDown", "cls": "", "text": "PDF下载", "href": ""},
            "caj": None,
        }
        self.pdf_bytes = b"%PDF-1.7\n% mock payload\n"
        self.pdf_name = "download.pdf"
        self.download_dir: Path | None = None
        self.clicks: list = []
        self.evaluated: list = []
        self.download_paths: list = []

    # -- 页面状态 ----------------------------------------------------------
    def navigate(self, url: str) -> dict:
        self.url = str(url)
        self.page_index = 0
        return {"frameId": "FRAME-1", "loaderId": "LOADER-1"}

    def rows(self) -> list:
        if self.page_index >= len(self.row_pages):
            return []
        return list(self.row_pages[self.page_index])

    def detail(self) -> dict:
        return dict(self.detail_by_url.get(self.url) or {})

    def buttons(self) -> dict:
        return dict(self.buttons_by_url.get(self.url, self.default_buttons))

    def body(self) -> str:
        return self.block_text

    # -- Runtime.evaluate 分派 --------------------------------------------
    def evaluate(self, expression: str):
        text = str(expression or "")
        self.evaluated.append(text)
        if "LM_BOOM" in text:
            raise RuntimeError("mock says no")
        if "LM_JS_ERROR" in text:
            return "__JS_ERROR__"
        if "LM_CNKI_BODY" in text:
            return self.body()
        if "LM_CNKI_ROWS" in text:
            return self.rows()
        if "LM_CNKI_DETAIL" in text:
            return self.detail()
        if "LM_CNKI_PAGENO" in text:
            return str(self.page_index + 1)
        if "LM_CNKI_NEXT" in text:
            if self.page_index + 1 >= len(self.row_pages):
                return False
            self.page_index += 1
            return True
        if "LM_CNKI_BUTTONS" in text:
            return self.buttons()
        if "LM_CNKI_CLICK" in text:
            return self.click(text)
        if "document.readyState" in text:
            return "complete"
        if "location.href" in text:
            return self.url
        if "document.title" in text:
            return self.title
        if "querySelector" in text:
            return True
        return None

    def click(self, expression: str) -> bool:
        self.clicks.append(expression)
        if self.block_after_click:
            self.block_text = "请拖动滑块完成验证"
            return True
        if self.download_dir is None:
            return False
        target = Path(self.download_dir) / self.pdf_name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.pdf_bytes)
        self.download_paths.append(target)
        return True


class MockCdpServer:
    """``/json`` 目标列表 + ``/devtools/page/<id>`` 上的 JSON-RPC WebSocket。"""

    def __init__(self, page: MockCnkiPage | None = None,
                 targets: list | None = None) -> None:
        self.page = page or MockCnkiPage()
        self.extra_targets = list(targets or [])
        self.port = 0
        self.methods: list = []
        self._runner = None
        self._site = None
        self._app = web.Application()
        self._app.router.add_get("/json", self._json)
        self._app.router.add_get("/devtools/page/{pid}", self._ws)

    async def start(self) -> "MockCdpServer":
        self._runner = web.AppRunner(self._app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await self._site.start()
        self.port = self._runner.addresses[0][1]
        return self

    async def close(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    def targets(self) -> list:
        page = {
            "id": "PAGE-1",
            "type": "page",
            "title": self.page.title,
            "url": self.page.url,
            "webSocketDebuggerUrl": "ws://127.0.0.1:%d/devtools/page/PAGE-1" % self.port,
        }
        return [page] + list(self.extra_targets)

    async def _json(self, _request: web.Request) -> web.Response:
        return web.json_response(self.targets())

    async def _ws(self, request: web.Request) -> web.StreamResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            try:
                frame = json.loads(message.data)
            except (TypeError, ValueError):
                continue
            if not isinstance(frame, dict):
                continue
            # 每答一条之前先发一条无 id 的异步事件：真实 Chrome 就这么干，
            # 把事件当成回包是手写 CDP 客户端最常见的死法。
            await ws.send_json({"method": "Page.frameNavigated",
                                "params": {"frame": {"id": "FRAME-1"}}})
            method = str(frame.get("method") or "")
            self.methods.append(method)
            try:
                result = self._dispatch(method, frame.get("params") or {})
            except Exception as exc:  # noqa: BLE001 - 故意回一个 CDP error
                await ws.send_json({"id": frame.get("id"),
                                    "error": {"code": -32000, "message": str(exc)}})
                continue
            await ws.send_json({"id": frame.get("id"), "result": result})
        return ws

    def _dispatch(self, method: str, params: dict) -> dict:
        if method in ("Page.enable", "Page.disable"):
            return {}
        if method in ("Browser.setDownloadBehavior", "Page.setDownloadBehavior"):
            self.page.download_dir = Path(str(params.get("downloadPath") or ""))
            return {}
        if method == "Page.navigate":
            return self.page.navigate(params.get("url") or "")
        if method == "Runtime.evaluate":
            value = self.page.evaluate(params.get("expression") or "")
            if value == "__JS_ERROR__":
                return {"result": {"type": "object"},
                        "exceptionDetails": {"text": "Uncaught",
                                             "exception": {"description": "TypeError: x"}}}
            kind = "object" if isinstance(value, (dict, list)) else (
                "boolean" if isinstance(value, bool) else "string")
            return {"result": {"type": kind, "value": value}}
        raise RuntimeError("unsupported method %s" % method)


# --------------------------------------------------------------------------- #
# 假 PDF 校验后端（与 Wave 35A 同款：不碰真实 PDF，零依赖零告警）
# --------------------------------------------------------------------------- #
class _Pixmap:
    width = 64
    height = 64
    samples = b"\x10" * (64 * 64)


class _FakeDoc:
    def __init__(self, pages):
        self.pages = pages

    def close(self):
        pass


class _FakeBackend:
    name = "fake-cn"

    def __init__(self, pages, metadata=None):
        self.pages = list(pages)
        self._metadata = dict(metadata or {})

    def open(self, _path):
        return _FakeDoc(self.pages)

    def needs_password(self, _doc):
        return False

    def authenticate(self, _doc, _password):
        return True

    def page_count(self, _doc):
        return len(self.pages)

    def render(self, _doc, _index, _scale):
        return _Pixmap()

    def page_text(self, _doc, index):
        return self.pages[index]

    def has_images(self, _doc, _index):
        return False

    def metadata(self, _doc):
        return dict(self._metadata)

    def close(self, _doc):
        pass


def thesis_pages(title: str = TITLE, author: str = AUTHOR,
                 institution: str = INSTITUTION, year: int = YEAR) -> list:
    return [
        "\n".join([institution, "硕士学位论文", title, "%s" % author, str(year)]),
        "\n".join(["第一章 绪论",
                   "本文讨论%s的研究路径，作者%s。" % (title, author)]),
    ]


# --------------------------------------------------------------------------- #
# 1. CDP 客户端
# --------------------------------------------------------------------------- #
class CdpClientGuardTests(unittest.TestCase):
    def test_a_non_loopback_host_is_refused(self):
        with self.assertRaises(CdpError) as caught:
            CdpClient(9333, host="10.0.0.5")
        self.assertEqual(caught.exception.code, "E_CDP_NON_LOOPBACK")
        with self.assertRaises(CdpError):
            CdpClient(9333, host="example.com")

    def test_port_9222_is_refused(self):
        with self.assertRaises(CdpError) as caught:
            CdpClient(9222)
        self.assertEqual(caught.exception.code, "E_CHROME_PORT_FORBIDDEN")

    def test_the_endpoint_check_accepts_loopback_aliases(self):
        self.assertEqual(check_endpoint("localhost", 9333), ("localhost", 9333))
        self.assertEqual(check_endpoint("127.0.0.1", "9333"), ("127.0.0.1", 9333))
        with self.assertRaises(CdpError):
            check_endpoint("127.0.0.1", True)

    def test_a_websocket_url_must_also_be_loopback(self):
        with self.assertRaises(CdpError) as caught:
            CdpTabSession("ws://evil.example/devtools/page/X")
        self.assertEqual(caught.exception.code, "E_CDP_NON_LOOPBACK")


class CdpClientSocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.mock = await MockCdpServer().start()
        await asyncio.sleep(0)

    async def asyncTearDown(self) -> None:
        await self.mock.close()
        await asyncio.sleep(0)

    async def test_list_targets_reads_the_json_directory(self):
        async with CdpClient(self.mock.port) as client:
            targets = await client.list_targets()
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].target_type, "page")
        self.assertEqual(targets[0].ws_url,
                         "ws://127.0.0.1:%d/devtools/page/PAGE-1" % self.mock.port)

    async def test_an_unreachable_port_is_not_a_crash(self):
        # 关掉的端口：必须是 E_CDP_UNREACHABLE，不是 aiohttp 的裸异常。
        mock = await MockCdpServer().start()
        port = mock.port
        await mock.close()
        async with CdpClient(port, timeout=3.0) as client:
            with self.assertRaises(CdpError) as caught:
                await client.list_targets()
        self.assertEqual(caught.exception.code, "E_CDP_UNREACHABLE")

    async def test_interleaved_events_do_not_break_id_matching(self):
        async with CdpClient(self.mock.port) as client:
            [target] = await client.list_targets()
            session = await client.connect_tab(target)
            self.assertEqual(await session.eval_js("document.title"), "中国知网-检索结果")
            self.assertEqual(await session.eval_js("location.href"), self.mock.page.url)
            # 每一条回包前都插了一条 Page.frameNavigated 事件；十条命令十条回包，
            # 一条都没串。
            self.assertEqual(self.mock.methods.count("Runtime.evaluate"), 2)
            await session.aclose()

    async def test_a_cdp_error_object_becomes_a_protocol_error(self):
        async with CdpClient(self.mock.port) as client:
            [target] = await client.list_targets()
            session = await client.connect_tab(target)
            with self.assertRaises(CdpError) as caught:
                await session.eval_js("LM_BOOM")
            self.assertEqual(caught.exception.code, "E_CDP_PROTOCOL")
            self.assertIn("mock says no", caught.exception.detail)
            await session.aclose()

    async def test_a_js_exception_becomes_a_js_error(self):
        async with CdpClient(self.mock.port) as client:
            [target] = await client.list_targets()
            session = await client.connect_tab(target)
            with self.assertRaises(CdpError) as caught:
                await session.eval_js("LM_JS_ERROR")
            self.assertEqual(caught.exception.code, "E_CDP_JS")
            await session.aclose()

    async def test_navigate_waits_for_ready_state_and_downloads_are_settled(self):
        async with CdpClient(self.mock.port) as client:
            [target] = await client.list_targets()
            session = await client.connect_tab(target)
            await session.navigate("https://kns.cnki.net/kcms/detail/detail.aspx?filename=X1")
            self.assertIn("filename=X1", self.mock.page.url)
            self.assertTrue(await session.wait_selector("#pdfDown", timeout=0.2))

            download = Path(self._tmpdir()) / "downloads"
            await session.set_download_behavior(download)
            self.assertEqual(self.mock.page.download_dir, download)
            before = {item.name for item in download.glob("*.pdf")}
            self.assertTrue(await session.eval_js("LM_CNKI_CLICK"))
            found = await session.wait_for_new_pdf(download, before, timeout=5.0)
            self.assertIsNotNone(found, "点击之后必须等到一个完整的 PDF")
            self.assertEqual(found.name, "download.pdf")
            await session.aclose()

    async def test_closing_leaves_nothing_behind(self):
        client = CdpClient(self.mock.port)
        [target] = await client.list_targets()
        session = await client.connect_tab(target)
        inner_http = session._http
        await client.aclose()
        self.assertIsNone(session._ws, "WebSocket 必须被显式关掉")
        self.assertTrue(inner_http.closed, "底层的 ClientSession 也必须关掉")
        with self.assertRaises(CdpError):
            await session.eval_js("document.title")

    def _tmpdir(self) -> str:
        if not hasattr(self, "_tmp"):
            self._tmp = tempfile.TemporaryDirectory()
            self.addCleanup(self._tmp.cleanup)
        return self._tmp.name


# --------------------------------------------------------------------------- #
# 2. 配置与设置接口
# --------------------------------------------------------------------------- #
class CnkiDelayConfigTests(unittest.TestCase):
    def test_defaults_are_the_polite_window(self):
        config = PortableConfig()
        self.assertEqual(config.cnki_delay_min, DEFAULT_CNKI_DELAY_MIN)
        self.assertEqual(config.cnki_delay_max, DEFAULT_CNKI_DELAY_MAX)
        self.assertEqual(DEFAULT_CNKI_DELAY_MIN, 3.0)
        self.assertEqual(DEFAULT_CNKI_DELAY_MAX, 6.0)
        self.assertEqual(config.to_dict()["cnki_delay_min"], 3.0)
        self.assertEqual(config.to_dict()["cnki_delay_max"], 6.0)

    def test_an_old_settings_file_still_loads(self):
        old = {"temp_max_age_days": 5, "ui_theme": "win11-dark"}
        config = PortableConfig.from_dict(old)
        self.assertEqual(config.cnki_delay_min, DEFAULT_CNKI_DELAY_MIN)
        self.assertEqual(config.cnki_delay_max, DEFAULT_CNKI_DELAY_MAX)

    def test_a_broken_stored_value_falls_back_instead_of_refusing_to_start(self):
        config = PortableConfig.from_dict({"cnki_delay_min": "abc", "cnki_delay_max": None})
        self.assertEqual(config.cnki_delay_min, DEFAULT_CNKI_DELAY_MIN)
        self.assertEqual(config.cnki_delay_max, DEFAULT_CNKI_DELAY_MAX)
        swapped = PortableConfig.from_dict({"cnki_delay_min": 8.0, "cnki_delay_max": 4.0})
        self.assertEqual((swapped.cnki_delay_min, swapped.cnki_delay_max), (4.0, 8.0),
                         "写反的一对就地交换，不悄悄改回默认")

    def test_explicit_values_are_enforced_not_clamped(self):
        for kwargs, code in (
            ({"cnki_delay_min": 1.0}, "E_CONFIG_CNKI_DELAY"),
            ({"cnki_delay_min": 2.0 - 0.01}, "E_CONFIG_CNKI_DELAY"),
            ({"cnki_delay_max": CNKI_DELAY_CEILING + 1}, "E_CONFIG_CNKI_DELAY"),
            ({"cnki_delay_min": 5.0, "cnki_delay_max": 3.0}, "E_CONFIG_CNKI_DELAY"),
            ({"cnki_delay_min": True}, "E_CONFIG_CNKI_DELAY"),
            ({"cnki_delay_min": float("nan")}, "E_CONFIG_CNKI_DELAY"),
            ({"cnki_delay_max": float("inf")}, "E_CONFIG_CNKI_DELAY"),
        ):
            with self.assertRaises(PortableError) as caught:
                PortableConfig(**kwargs)
            self.assertEqual(caught.exception.code, code, kwargs)

    def test_the_floor_and_ceiling_are_exact(self):
        low = PortableConfig(cnki_delay_min=CNKI_DELAY_FLOOR,
                             cnki_delay_max=CNKI_DELAY_CEILING)
        self.assertEqual(low.cnki_delay_min, 2.0)
        self.assertEqual(low.cnki_delay_max, 60.0)


# --------------------------------------------------------------------------- #
# 公共 HTTP 脚手架
# --------------------------------------------------------------------------- #
class _AppCase(unittest.IsolatedAsyncioTestCase):
    page: MockCnkiPage

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.library_dir = base / "lib-cn"
        self.library_dir.mkdir()
        self.web_dir = base / "web"
        self.web_dir.mkdir()
        (self.web_dir / "index.html").write_text("<!doctype html><html></html>",
                                                 encoding="utf-8")

        self.page = MockCnkiPage()
        self.mock = await MockCdpServer(self.page).start()
        self.config = PortableConfig(campus_chrome_port=self.mock.port)
        self.paths = init_portable_root(self.root)
        save_config(self.paths, self.config)

        self.register_library()
        self.pipeline = PipelineManager(self.root, config=self.config)
        self.bridge = Stage3Bridge(self.root)
        self.bridge.cnki_validator_backend = _FakeBackend(thesis_pages())
        self.handle = await start_server(
            self.root, self.web_dir, config=self.config,
            pipeline_manager=self.pipeline, stage3_bridge=self.bridge,
            cnki_cdp_factory=CdpClient, cnki_sleep_fn=_instant)
        self.base_url = "http://127.0.0.1:%d" % self.handle.port
        self.session = ClientSession()
        await asyncio.sleep(0)

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await self.mock.close()
        await asyncio.sleep(0.05)
        self.pipeline.shutdown(timeout=5.0)
        self._tmp.cleanup()

    # -- helpers -----------------------------------------------------------
    def register_library(self) -> None:
        database = Database(self.root)
        try:
            database.register_library("lib-cn", "中文库", str(self.library_dir))
        finally:
            database.close()

    def headers(self) -> dict:
        return {TOKEN_HEADER: self.handle.token}

    async def post(self, path: str, payload: dict | None = None):
        async with self.session.post(self.base_url + path, json=payload or {},
                                     headers=self.headers()) as response:
            return response.status, await response.json()

    async def get(self, path: str):
        async with self.session.get(self.base_url + path,
                                    headers=self.headers()) as response:
            return response.status, await response.json()

    async def wait_state(self, path: str, wanted, timeout: float = 20.0) -> dict:
        """轮询 ``/status``，直到 ``state`` 落进 ``wanted``。"""
        deadline = time.monotonic() + timeout
        snapshot = {}
        while time.monotonic() < deadline:
            _status, snapshot = await self.get(path)
            if snapshot.get("state") in wanted:
                return snapshot
            await asyncio.sleep(0.02)
        self.fail("任务没有在 %.1fs 内进入 %s：%s" % (timeout, wanted, snapshot))

    def seed_job(self, records) -> int:
        """直接建一个"Stage-2 已完成但没拿到 PDF"的作业：Stage-3 的输入就是这个。"""
        database = Database(self.root)
        try:
            job_id = database.create_job("lib-cn", "stage2")
            for record in records:
                database.upsert_work(doi=record.doi, kind=record.kind,
                                     title=record.title,
                                     first_author_family=record.first_author_family,
                                     year=record.year, bib=record.to_dict(),
                                     external_ids=record.db_external_ids(),
                                     language=record.language or None)
                database.add_job_item(job_id, record.item_key, source="stage2")
        finally:
            database.close()
        return job_id

    def open_db(self):
        return _ClosingDatabase(self.root)


class _ClosingDatabase:
    """``Database`` 持有排他锁：检查完立刻放。"""

    def __init__(self, root):
        self._database = Database(root)

    def __enter__(self):
        return self._database

    def __exit__(self, *exc_info):
        self._database.close()
        return False


# --------------------------------------------------------------------------- #
# 3. 纯函数：阻断识别 / 编号 / 匹配 / 候选
# --------------------------------------------------------------------------- #
class CnkiSignalTests(unittest.TestCase):
    def test_captcha_wins_over_everything_else(self):
        reason, detail = detect_cnki_block_signal(
            "https://kns.cnki.net/x", "安全验证", "请登录后拖动滑块完成验证")
        self.assertEqual(reason, BLOCK_CAPTCHA)
        self.assertIn("滑块", detail)

    def test_login_walls_are_recognised(self):
        self.assertEqual(detect_cnki_block_signal(
            "https://login.cnki.net/login", "", "")[0], BLOCK_LOGIN)
        self.assertEqual(detect_cnki_block_signal(
            "https://kns.cnki.net/x", "", "机构登录 / CARSI 校外访问")[0], BLOCK_LOGIN)
        self.assertEqual(detect_cnki_block_signal(
            "https://kns.cnki.net/x", "请先登录", "")[0], BLOCK_LOGIN)

    def test_a_normal_page_with_a_login_link_is_not_a_login_wall(self):
        # 知网每张结果页右上角都挂着"登录"，把它当阻断等于让链路第一天就废掉。
        self.assertIsNone(detect_cnki_block_signal(
            "https://kns.cnki.net/kns8s/defaultresult/index?kw=x",
            "中国知网-检索结果", "高级检索 出版物检索 登录 注册 我的图书馆"))

    def test_rate_limit_and_paywall(self):
        self.assertEqual(detect_cnki_block_signal(
            "https://kns.cnki.net/x", "", "访问过于频繁，请稍后再试")[0], BLOCK_RATE_LIMIT)
        self.assertEqual(detect_cnki_block_signal(
            "https://kns.cnki.net/x", "", "您所在的机构未订购该文献")[0], BLOCK_PAYWALL)

    def test_cnki_ids_are_extracted_from_the_three_url_shapes(self):
        self.assertEqual(parse_cnki_id_from_url(JOURNAL_URL), "CJFD:JYYJ202401002")
        self.assertEqual(parse_cnki_id_from_url(DETAIL_URL), "CDFD:1023123456.nh")
        self.assertEqual(parse_cnki_id_from_url(
            "https://kns.cnki.net/kcms2/article/abstract?v=abc&dbname=CDFD2023"
            "&filename=1023123456.nh"), "CDFD:1023123456.nh")
        self.assertEqual(parse_cnki_id_from_url("https://kns.cnki.net/"), "")
        self.assertEqual(parse_cnki_id_from_url(""), "")

    def test_a_captured_item_is_confirmed_and_queueable(self):
        record = cnki_item_to_bib_record({
            "title": TITLE, "authors": AUTHOR, "source": INSTITUTION,
            "year": "2023", "url": DETAIL_URL, "dbcode": "CDFD",
            "doc_type_hint": "硕士学位论文"})
        self.assertEqual(record.confirmation_status, "confirmed")
        self.assertEqual(record.decided_by, "auto")
        self.assertEqual(record.tier, "A")
        self.assertEqual(record.language, "zh")
        self.assertEqual(record.doc_type, "THESIS")
        self.assertEqual(record.degree, "硕士")
        self.assertEqual(dict(record.external_ids), {"cnki": "CDFD:1023123456.nh"})
        self.assertEqual(record.source_url, DETAIL_URL)
        self.assertTrue(record.is_queueable, "抓下来就能直接入队")

    def test_an_item_without_a_title_stays_unconfirmed(self):
        record = cnki_item_to_bib_record({"authors": AUTHOR, "year": 2020})
        self.assertEqual(record.confirmation_status, "review")
        self.assertFalse(record.is_queueable)

    def test_candidate_detection(self):
        self.assertTrue(is_cnki_candidate_item({"publisher_hint": "cnki"}))
        self.assertTrue(is_cnki_candidate_item({"external_ids": {"cnki": "CJFD:1"}}))
        self.assertTrue(is_cnki_candidate_item({"landing_url": DETAIL_URL}))
        self.assertTrue(is_cnki_candidate_item({"title": TITLE, "language": "zh"}))
        self.assertFalse(is_cnki_candidate_item(
            {"title": "Deep learning", "doi": "10.1038/nature14539",
             "publisher_hint": "nature"}))
        self.assertFalse(is_cnki_candidate_item({"title": "Deep learning"}))
        self.assertFalse(is_cnki_candidate_item(None))

    def test_high_confidence_matching_needs_title_and_author(self):
        rows = [
            {"title": TITLE, "authors": "张三, 李四"},
            {"title": "深度学习在教学设计中的应用研究综述", "authors": "王五"},
        ]
        self.assertEqual(pick_cnki_match(TITLE, AUTHOR, rows)["authors"], "张三, 李四")
        self.assertIsNone(pick_cnki_match(TITLE, "赵六", rows), "作者对不上就不认")
        self.assertIsNone(pick_cnki_match("完全无关的题目", AUTHOR, rows))


# --------------------------------------------------------------------------- #
# 4. 能力 A：抓取当前标签页
# --------------------------------------------------------------------------- #
class CaptureRouteTests(_AppCase):
    def search_rows(self, page: int = 1) -> list:
        if page == 1:
            return [{"title": TITLE, "authors": AUTHOR, "source": INSTITUTION,
                     "year": str(YEAR), "dbcode": "CDFD", "dbname": "CDFD2023",
                     "filename": "1023123456.nh", "url": DETAIL_URL}]
        return [{"title": JOURNAL_TITLE, "authors": JOURNAL_AUTHOR, "source": JOURNAL,
                 "year": str(JOURNAL_YEAR), "dbcode": "CJFD", "dbname": "CJFD2024",
                 "filename": "JYYJ202401002", "url": JOURNAL_URL}]

    async def test_a_single_search_page_becomes_a_queueable_session(self):
        self.page.row_pages = [self.search_rows(1)]
        status, body = await self.post("/api/discover/cnki/capture", {"max_pages": 1})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["captured_count"], 1)
        self.assertEqual(body["pages_captured"], 1)
        self.assertEqual(body["page_title"], "中国知网-检索结果")

        session_id = body["session_id"]
        self.assertEqual(body["session"]["input_kind"], "cnki_cdp")
        self.assertTrue(body["session"]["source_name"].startswith("Chrome :%d"
                                                                 % self.mock.port))
        self.assertEqual(body["session"]["status"], "completed")

        status, rows = await self.get("/api/discover/sessions/%s/rows" % session_id)
        self.assertEqual(status, 200)
        [row] = rows["rows"]
        self.assertEqual(row["title"], TITLE)
        self.assertEqual(row["confirmation_status"], "confirmed")
        self.assertEqual(dict(row["external_ids"]), {"cnki": "CDFD:1023123456.nh"})
        self.assertTrue(BibRecord.from_dict(row).is_queueable,
                        "抓取结果必须能直接进 Stage-2 队列")

    async def test_two_pages_are_turned_with_a_polite_pause(self):
        self.page.row_pages = [self.search_rows(1), self.search_rows(2)]
        status, body = await self.post("/api/discover/cnki/capture", {"max_pages": 2})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["captured_count"], 2)
        self.assertEqual(body["pages_captured"], 2)
        self.assertTrue(any("LM_CNKI_NEXT" in expr for expr in self.page.evaluated))

    async def test_a_detail_page_is_read_as_one_record(self):
        self.page.url = DETAIL_URL
        self.page.detail_by_url = {DETAIL_URL: {
            "title": TITLE, "authors": AUTHOR, "source": INSTITUTION,
            "year": str(YEAR), "dbcode": "CDFD", "dbname": "CDFD2023",
            "filename": "1023123456.nh", "url": DETAIL_URL,
            "doc_type_hint": "硕士学位论文"}}
        status, body = await self.post("/api/discover/cnki/capture", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["captured_count"], 1)
        self.assertEqual(body["pages_captured"], 1)
        self.assertFalse(any("LM_CNKI_ROWS" in expr for expr in self.page.evaluated),
                         "详情页不该去读检索表")

    async def test_a_captcha_stops_with_409_and_asks_for_a_human(self):
        self.page.block_text = "安全验证：请拖动滑块完成验证"
        status, body = await self.post("/api/discover/cnki/capture", {})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_CNKI_NEED_HUMAN")
        self.assertEqual(body["pause_reason"], BLOCK_CAPTCHA)

    async def test_no_cnki_tab_means_400_with_a_hint(self):
        self.page.url = "https://example.com/"
        self.page.title = "Example Domain"
        status, body = await self.post("/api/discover/cnki/capture", {})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_CNKI_TAB_NOT_FOUND")
        self.assertIn("知网", body["detail"])

    async def test_max_pages_out_of_range_is_rejected(self):
        for value in (0, 11, "x", True):
            status, body = await self.post("/api/discover/cnki/capture",
                                           {"max_pages": value})
            self.assertEqual(status, 400, (value, body))
            self.assertEqual(body["error"], "E_CNKI_MAX_PAGES")


# --------------------------------------------------------------------------- #
# 5. 能力 B：按需补查
# --------------------------------------------------------------------------- #
class EnrichRouteTests(_AppCase):
    def seed_session(self, records) -> str:
        store = DiscoverySessionStore(self.root)
        session_id = store.create_session([], input_kind="batch", resumable=False)
        store.record_file_result(session_id, 1, display_name="refs.txt", records=records)
        return session_id

    def test_enrich_fills_the_blanks_and_confirms_the_row(self):
        raw = BibRecord(title=TITLE, authors=(AUTHOR,), language="zh",
                        confirmation_status="review", source="gb7714")
        store = DiscoverySessionStore(self.root)
        session_id = store.create_session([], input_kind="batch", resumable=False)
        store.record_file_result(session_id, 1, display_name="refs.txt", records=[raw])
        rows = store.all_rows(session_id)
        self.assertFalse(rows[0].get("is_queueable"))
        self.assertEqual(rows[0]["confirmation_status"], "review")

    async def test_enrich_fills_the_blanks_and_confirms_the_row(self):
        raw = BibRecord(title=TITLE, authors=(AUTHOR,), language="zh",
                        confirmation_status="review", source="gb7714")
        session_id = self.seed_session([raw])
        self.page.row_pages = [[{"title": TITLE, "authors": AUTHOR,
                                 "source": INSTITUTION, "year": str(YEAR),
                                 "dbcode": "CDFD", "filename": "1023123456.nh",
                                 "url": DETAIL_URL}]]
        self.page.detail_by_url = {DETAIL_URL: {
            "title": TITLE, "authors": AUTHOR, "source": INSTITUTION,
            "year": str(YEAR), "dbcode": "CDFD", "filename": "1023123456.nh",
            "url": DETAIL_URL, "doc_type_hint": "硕士学位论文"}}

        status, body = await self.post(
            "/api/discover/sessions/%s/enrich-cnki" % session_id, {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"]["total"], 1)

        snapshot = await self.wait_state(
            "/api/discover/sessions/%s/enrich-cnki/status" % session_id, ("DONE",))
        self.assertEqual(snapshot["enriched"], 1, snapshot)

        store = DiscoverySessionStore(self.root)
        [row] = store.all_rows(session_id)
        self.assertEqual(row["confirmation_status"], "confirmed")
        self.assertEqual(dict(row["external_ids"]), {"cnki": "CDFD:1023123456.nh"})
        self.assertEqual(row["year"], YEAR)
        self.assertEqual(row["institution"], INSTITUTION)
        self.assertEqual(row["source_url"], DETAIL_URL)

    async def test_a_captcha_pauses_and_resume_finishes_the_same_row(self):
        raw = BibRecord(title=TITLE, authors=(AUTHOR,), language="zh",
                        confirmation_status="review")
        other = BibRecord(title=JOURNAL_TITLE, authors=(JOURNAL_AUTHOR,), language="zh",
                          confirmation_status="review")
        session_id = self.seed_session([raw, other])
        self.page.row_pages = [[{"title": TITLE, "authors": AUTHOR,
                                 "source": INSTITUTION, "year": str(YEAR),
                                 "dbcode": "CDFD", "filename": "1023123456.nh",
                                 "url": DETAIL_URL}]]
        self.page.block_text = "请拖动滑块完成验证"

        status, _body = await self.post(
            "/api/discover/sessions/%s/enrich-cnki" % session_id, {})
        self.assertEqual(status, 200)
        paused = await self.wait_state(
            "/api/discover/sessions/%s/enrich-cnki/status" % session_id,
            ("PAUSED_NEED_HUMAN",))
        self.assertEqual(paused["pause_reason"], BLOCK_CAPTCHA)
        self.assertEqual(paused["current_index"], 0, "暂停不推进游标")
        self.assertEqual(paused["enriched"], 0)

        # 人过了验证码：清掉阻断再继续，必须从"这一条"重来。
        self.page.block_text = ""
        status, body = await self.post(
            "/api/discover/sessions/%s/enrich-cnki/resume" % session_id, {})
        self.assertEqual(status, 200, body)
        done = await self.wait_state(
            "/api/discover/sessions/%s/enrich-cnki/status" % session_id, ("DONE",))
        self.assertEqual(done["enriched"], 1)
        self.assertEqual(done["completed"], 2)

    async def test_stop_terminates_the_background_task(self):
        raw = BibRecord(title=TITLE, authors=(AUTHOR,), language="zh",
                        confirmation_status="review")
        session_id = self.seed_session([raw])
        self.page.block_text = "访问过于频繁，请稍后再试"
        await self.post("/api/discover/sessions/%s/enrich-cnki" % session_id, {})
        await self.wait_state("/api/discover/sessions/%s/enrich-cnki/status" % session_id,
                              ("PAUSED_NEED_HUMAN",))
        status, body = await self.post(
            "/api/discover/sessions/%s/enrich-cnki/stop" % session_id, {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"]["state"], "STOPPED")
        self.assertEqual(body["status"]["pause_reason"], "")

    async def test_a_second_start_while_busy_is_409(self):
        raw = BibRecord(title=TITLE, authors=(AUTHOR,), language="zh",
                        confirmation_status="review")
        session_id = self.seed_session([raw])
        self.page.block_text = "机构登录 / CARSI"
        await self.post("/api/discover/sessions/%s/enrich-cnki" % session_id, {})
        await self.wait_state("/api/discover/sessions/%s/enrich-cnki/status" % session_id,
                              ("PAUSED_NEED_HUMAN",))
        status, body = await self.post(
            "/api/discover/sessions/%s/enrich-cnki" % session_id, {})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_CNKI_ENRICH_BUSY")
        await self.post("/api/discover/sessions/%s/enrich-cnki/stop" % session_id, {})

    async def test_an_unknown_session_is_404(self):
        status, body = await self.post("/api/discover/sessions/ds-nope/enrich-cnki", {})
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_CNKI_SESSION_NOT_FOUND")


# --------------------------------------------------------------------------- #
# 6. 能力 C：Stage-3 批量下 PDF
# --------------------------------------------------------------------------- #
class Stage3RouteTests(_AppCase):
    def thesis_record(self, **overrides) -> BibRecord:
        fields = dict(title=TITLE, authors=(AUTHOR,), first_author_family=AUTHOR,
                      year=YEAR, institution=INSTITUTION, degree="硕士",
                      doc_type="THESIS", language="zh", source_url=DETAIL_URL,
                      external_ids=(("cnki", "CDFD:1023123456.nh"),),
                      confirmation_status="confirmed", decided_by="auto", tier="A")
        fields.update(overrides)
        return BibRecord(**fields)

    async def test_a_pdf_is_downloaded_archived_and_marked_success(self):
        job_id = self.seed_job([self.thesis_record()])
        self.page.detail_by_url = {DETAIL_URL: {
            "title": TITLE, "authors": AUTHOR, "source": INSTITUTION,
            "year": str(YEAR), "dbcode": "CDFD", "filename": "1023123456.nh",
            "url": DETAIL_URL, "doc_type_hint": "硕士学位论文"}}

        status, body = await self.post("/api/stage3/cnki/start", {"job_id": job_id})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"]["total"], 1)

        snapshot = await self.wait_state("/api/stage3/cnki/status", ("DONE",))
        self.assertEqual(snapshot["archived"], 1, snapshot)
        self.assertEqual(snapshot["failed"], 0, snapshot)
        [entry] = snapshot["items"]
        self.assertEqual(entry["status"], "ARCHIVED")
        self.assertTrue(entry["archived_rel_path"].startswith("Zh/"),
                        entry["archived_rel_path"])

        with self.open_db() as database:
            row = database._conn.execute(
                "SELECT state, error_code FROM job_items WHERE job_id = ?",
                (job_id,)).fetchone()
            self.assertEqual(row["state"], "SUCCESS")
        archived = list(self.library_dir.rglob("*.pdf"))
        self.assertEqual(len(archived), 1, "归档必须真的落在库目录里")
        self.assertIn(TITLE, archived[0].name)

    async def test_an_item_without_a_detail_url_is_located_by_search(self):
        record = self.thesis_record(source_url="", external_ids=(),
                                    work_key="")
        job_id = self.seed_job([record])
        self.page.row_pages = [[{"title": TITLE, "authors": AUTHOR,
                                 "source": INSTITUTION, "year": str(YEAR),
                                 "dbcode": "CDFD", "filename": "1023123456.nh",
                                 "url": DETAIL_URL}]]
        self.page.detail_by_url = {DETAIL_URL: {
            "title": TITLE, "authors": AUTHOR, "source": INSTITUTION,
            "year": str(YEAR), "dbcode": "CDFD", "filename": "1023123456.nh",
            "url": DETAIL_URL, "doc_type_hint": "硕士学位论文"}}

        status, body = await self.post("/api/stage3/cnki/start", {"job_id": job_id})
        self.assertEqual(status, 200, body)
        snapshot = await self.wait_state("/api/stage3/cnki/status", ("DONE",))
        self.assertEqual(snapshot["archived"], 1, snapshot)
        self.assertTrue(any("LM_CNKI_ROWS" in expr for expr in self.page.evaluated),
                        "没有详情页时必须先在知网检索一次")

    async def test_a_caj_only_item_is_marked_and_does_not_block_the_batch(self):
        first = self.thesis_record()
        second = self.thesis_record(
            title=JOURNAL_TITLE, authors=(JOURNAL_AUTHOR,),
            first_author_family=JOURNAL_AUTHOR, year=JOURNAL_YEAR,
            source_url=JOURNAL_URL, institution="", degree="", doc_type="JOURNAL",
            external_ids=(("cnki", "CJFD:JYYJ202401002"),))
        job_id = self.seed_job([first, second])
        self.page.buttons_by_url = {
            DETAIL_URL: {"pdf": None,
                         "caj": {"id": "cajDown", "cls": "", "text": "CAJ下载",
                                 "href": ""}},
            JOURNAL_URL: {"pdf": {"id": "pdfDown", "cls": "", "text": "PDF下载",
                                  "href": ""}, "caj": None},
        }
        self.page.detail_by_url = {JOURNAL_URL: {
            "title": JOURNAL_TITLE, "authors": JOURNAL_AUTHOR, "source": JOURNAL,
            "year": str(JOURNAL_YEAR), "dbcode": "CJFD", "filename": "JYYJ202401002",
            "url": JOURNAL_URL}}
        self.bridge.cnki_validator_backend = _FakeBackend(
            thesis_pages(JOURNAL_TITLE, JOURNAL_AUTHOR, JOURNAL, JOURNAL_YEAR))

        status, body = await self.post("/api/stage3/cnki/start", {"job_id": job_id})
        self.assertEqual(status, 200, body)
        snapshot = await self.wait_state("/api/stage3/cnki/status", ("DONE",))
        self.assertEqual(snapshot["caj_only"], 1, snapshot)
        self.assertEqual(snapshot["archived"], 1, snapshot)
        statuses = {entry["status"] for entry in snapshot["items"]}
        self.assertEqual(statuses, {"CAJ_ONLY", "ARCHIVED"})

        with self.open_db() as database:
            row = database._conn.execute(
                "SELECT error_code, state FROM job_items WHERE job_id = ?"
                " ORDER BY id", (job_id,)).fetchall()
            self.assertEqual(row[0]["error_code"], "CAJ_ONLY")
            self.assertNotEqual(row[0]["state"], "SUCCESS", "CAJ 条目不能算成功")
            self.assertEqual(row[1]["state"], "SUCCESS")

    async def test_a_login_wall_pauses_and_resume_finishes_the_item(self):
        job_id = self.seed_job([self.thesis_record()])
        self.page.detail_by_url = {DETAIL_URL: {
            "title": TITLE, "authors": AUTHOR, "source": INSTITUTION,
            "year": str(YEAR), "dbcode": "CDFD", "filename": "1023123456.nh",
            "url": DETAIL_URL, "doc_type_hint": "硕士学位论文"}}
        self.page.block_after_click = True

        status, body = await self.post("/api/stage3/cnki/start", {"job_id": job_id})
        self.assertEqual(status, 200, body)
        paused = await self.wait_state("/api/stage3/cnki/status", ("PAUSED_NEED_HUMAN",))
        self.assertEqual(paused["pause_reason"], BLOCK_CAPTCHA)
        self.assertEqual(paused["archived"], 0)
        self.assertEqual(paused["current_index"], 0)

        self.page.block_after_click = False
        self.page.block_text = ""
        status, body = await self.post("/api/stage3/cnki/resume", {})
        self.assertEqual(status, 200, body)
        done = await self.wait_state("/api/stage3/cnki/status", ("DONE",))
        self.assertEqual(done["archived"], 1, done)
        self.assertEqual(len(done["items"]), 1, "resume 不该为同一条再追加一行摘要")

    async def test_stop_leaves_a_clean_state(self):
        job_id = self.seed_job([self.thesis_record()])
        self.page.block_text = "机构登录 / CARSI"
        status, _body = await self.post("/api/stage3/cnki/start", {"job_id": job_id})
        self.assertEqual(status, 200)
        await self.wait_state("/api/stage3/cnki/status", ("PAUSED_NEED_HUMAN",))
        status, body = await self.post("/api/stage3/cnki/stop", {})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["status"]["state"], "STOPPED")

    async def test_a_second_start_while_busy_is_409(self):
        job_id = self.seed_job([self.thesis_record()])
        self.page.block_text = "机构未订购"
        await self.post("/api/stage3/cnki/start", {"job_id": job_id})
        await self.wait_state("/api/stage3/cnki/status", ("PAUSED_NEED_HUMAN",))
        status, body = await self.post("/api/stage3/cnki/start", {"job_id": job_id})
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_CNKI_STAGE3_BUSY")
        await self.post("/api/stage3/cnki/stop", {})

    async def test_an_english_only_job_has_no_candidates(self):
        english = BibRecord(title="Deep learning", year=2015, doi="10.1038/nature14539",
                            confirmation_status="confirmed")
        job_id = self.seed_job([english])
        status, body = await self.post("/api/stage3/cnki/start", {"job_id": job_id})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_CNKI_NO_CANDIDATES")


# --------------------------------------------------------------------------- #
# 7. 出口桥：两套 external_ids 键名都要认得
# --------------------------------------------------------------------------- #
class ExporterExternalIdTests(unittest.TestCase):
    def test_both_key_names_map_to_the_same_publisher_hint(self):
        from litman.reporting.exporter import publisher_hint_for

        for ids, expected in (
            ({"cnki": "CJFD:1"}, "cnki"),
            ({"cnki_id": "CJFD:1"}, "cnki"),
            ({"wanfang": "WF1"}, "wanfang"),
            ({"cqvip": "7100123"}, "vip"),
            ({"ncpssd": "N1"}, "ncpssd"),
            ({"pubscholar": "P1"}, "pubscholar"),
        ):
            self.assertEqual(publisher_hint_for(doi=None, external_ids=ids), expected, ids)

    def test_a_doi_prefix_still_wins(self):
        from litman.reporting.exporter import publisher_hint_for

        self.assertEqual(
            publisher_hint_for(doi="10.1038/nature14539",
                               external_ids={"cnki": "CJFD:1"}), "nature")


# --------------------------------------------------------------------------- #
# 8. 设置接口：两个新键的读写与拒绝
# --------------------------------------------------------------------------- #
class SettingsRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        web_dir = base / "web"
        web_dir.mkdir()
        (web_dir / "index.html").write_text("<!doctype html><html></html>",
                                            encoding="utf-8")
        save_config(init_portable_root(self.root), PortableConfig())
        self.handle = await start_server(self.root, web_dir)
        self.base_url = "http://127.0.0.1:%d" % self.handle.port
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    def headers(self) -> dict:
        return {TOKEN_HEADER: self.handle.token}

    async def patch(self, payload: dict):
        async with self.session.patch(self.base_url + "/api/settings/ui", json=payload,
                                      headers=self.headers()) as response:
            return response.status, await response.json()

    async def test_defaults_are_served_and_a_legal_update_persists(self):
        async with self.session.get(self.base_url + "/api/settings/ui",
                                    headers=self.headers()) as response:
            body = await response.json()
        self.assertEqual(body["settings"]["cnki_delay_min"], 3.0)
        self.assertEqual(body["settings"]["cnki_delay_max"], 6.0)

        status, body = await self.patch({"cnki_delay_min": 4.0, "cnki_delay_max": 9.0})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["settings"]["cnki_delay_min"], 4.0)
        self.assertEqual(body["settings"]["cnki_delay_max"], 9.0)
        saved = json.loads((Path(self.root) / "config" / "settings.json")
                           .read_text(encoding="utf-8"))
        self.assertEqual(saved["cnki_delay_min"], 4.0)

    async def test_a_floor_violation_and_a_swapped_pair_are_refused(self):
        for payload in ({"cnki_delay_min": 1.0},
                        {"cnki_delay_max": 99},
                        {"cnki_delay_min": 5.0, "cnki_delay_max": 2.5}):
            status, body = await self.patch(payload)
            self.assertEqual(status, 400, (payload, body))
            self.assertEqual(body["error"], "E_CONFIG_CNKI_DELAY")
        saved = json.loads((Path(self.root) / "config" / "settings.json")
                           .read_text(encoding="utf-8"))
        self.assertEqual(saved["cnki_delay_min"], 3.0, "被拒的写入不得落盘")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
