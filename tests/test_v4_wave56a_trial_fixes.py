"""V4.5 Wave 56A：实机复测修复（网页 AI 体验 + 知网批量下载打通）。

全程离线：HTTP 与 CDP 一律走注入的假客户端/假端口探针，测试进程零真实网络、
零真实 Chrome、零真实 PDF 归档。覆盖：

1. ``CdpClient.create_tab`` 三条路径（PUT /json/new → 405 回退 GET → CDP
   ``Target.createTarget``）+ 无页面时报错；
2. 网页 AI 自动新建标签页、ChatGPT/Claude ``ephemeral=True`` 走临时对话 URL、
   DeepSeek 复用同一标签页、发送前记录 ``baseline_hash`` 且复用同对话时
   ``WebAiWatchManager`` 跳过上一轮旧回答；
3. 中国期刊 / 知网 DOI 规则（``is_cn_journal_doi`` / ``classify_publisher_hint`` /
   ``publisher_hint_for`` / ``is_cnki_candidate_item``），外文 DOI 不误判；
4. ``CnkiStage3Manager``：带中国期刊 DOI 的中 / 英文标题条目不再 0 候选；
   英文标题有 DOI 时优先按 DOI 在知网检索；无标签页时自动 ``create_tab``；
5. ``search_api`` 在 ``E_CDP_UNREACHABLE`` 时自动拉起 Chrome（launcher 可注入）
   并重试一次（send / open-cnki 两条路）；
6. 前端 UI 契约：临时/复用对话开关与站点标记、登录后重试发送按钮、重复错误
   去重、Stage-3 勾选直传 ``job_item_ids`` 与局部 ``cnkiError`` 报错、i18n
   0 缺 0 重与行数天花板。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import ClientSession, web

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from litman.acquisition.cdp_client import CdpClient, CdpError, CdpTarget  # noqa: E402
from litman.acquisition.cnki_parser import (  # noqa: E402
    cnki_search_url,
    is_cn_journal_doi,
    is_cnki_candidate_item,
)
from litman.acquisition.cnki_tasks import CnkiStage3Manager  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery import search_ai as ai  # noqa: E402
from litman.discovery import search_web_cdp as cdp  # noqa: E402
from litman.discovery.search_engine import SearchParams  # noqa: E402
from litman.discovery.search_web_watch import WebAiWatchManager  # noqa: E402
from litman.discovery.bib_record import BibRecord  # noqa: E402
from litman.portable import (PortableConfig, init_portable_root,  # noqa: E402
                             save_config)
from litman.reporting.exporter import (  # noqa: E402
    classify_publisher_hint,
    publisher_hint_for,
)
from litman.server import search_api  # noqa: E402

UI = REPO / "ui" / "src"
PAGES = UI / "pages"
DISCOVER = PAGES / "discover"
ACQUIRE = PAGES / "acquire"
STYLES = UI / "styles"
EN = UI / "i18n" / "en.ts"

TITLE_CN = "深度学习在教学设计中的应用研究"
DETAIL_URL = "https://kns.cnki.net/kcms2/article/abstract?v=abc&filename=1023123456.nh"
DOI_CNKI = "10.13907/j.cnki.nykxyj.20250418.001"
DOI_JSSN = "10.3785/j.issn.1008-9209.2024.12.161"

OLD_TEXT = (ai.SEARCH_START_MARKER + "\n"
            + json.dumps({"summary": "旧回答",
                          "items": [{"title": "Old Paper", "doi": "10.1000/old"}]},
                         ensure_ascii=False)
            + "\n" + ai.SEARCH_END_MARKER)
NEW_TEXT = (ai.SEARCH_START_MARKER + "\n"
            + json.dumps({"summary": "新回答",
                          "items": [{"title": "New Paper", "doi": "10.1000/new"}]},
                         ensure_ascii=False)
            + "\n" + ai.SEARCH_END_MARKER)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _lines(path: Path) -> int:
    return len(_read(path).splitlines())


async def _instant(_seconds) -> None:
    return None


def _target(target_id="T1", url="https://chat.deepseek.com/", *,
            title="DeepSeek", target_type="page"):
    return CdpTarget(id=target_id, target_type=target_type, title=title, url=url,
                     ws_url="ws://127.0.0.1:9333/devtools/page/" + target_id)


# --------------------------------------------------------------------------- #
# 1. CdpClient.create_tab 三条路径
# --------------------------------------------------------------------------- #
class _FakeResponse:
    def __init__(self, status: int, payload=None):
        self.status = status
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return False

    async def json(self, content_type=None):
        return self._payload


class _FakeHttp:
    def __init__(self, responder):
        self.responder = responder
        self.calls: list = []

    def request(self, method, url):
        self.calls.append((method, url))
        return self.responder(method, url)


class CreateTabTests(unittest.IsolatedAsyncioTestCase):
    async def test_put_json_new_creates_a_tab_and_encodes_url(self) -> None:
        client = CdpClient(9333)
        url = "https://chatgpt.com/?temporary-chat=true"
        http = _FakeHttp(lambda method, _url: _FakeResponse(200, {
            "id": "NEW1", "type": "page", "title": "ChatGPT", "url": url,
            "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/NEW1"}))
        with mock.patch.object(CdpClient, "_ensure", mock.AsyncMock(return_value=http)):
            target = await client.create_tab(url)
        self.assertEqual(target.id, "NEW1")
        self.assertEqual(target.ws_url, "ws://127.0.0.1:9333/devtools/page/NEW1")
        self.assertEqual(len(http.calls), 1)
        self.assertEqual(http.calls[0][0], "PUT")
        self.assertTrue(http.calls[0][1].startswith("http://127.0.0.1:9333/json/new?"))

    async def test_put_405_falls_back_to_get(self) -> None:
        client = CdpClient(9333)

        def responder(method, _url):
            if method == "PUT":
                return _FakeResponse(405, None)
            return _FakeResponse(200, {
                "id": "NEW2", "type": "page", "title": "T", "url": "https://a.example/",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9333/devtools/page/NEW2"})

        http = _FakeHttp(responder)
        with mock.patch.object(CdpClient, "_ensure", mock.AsyncMock(return_value=http)):
            target = await client.create_tab("https://a.example/")
        self.assertEqual(target.id, "NEW2")
        self.assertEqual([method for method, _url in http.calls], ["PUT", "GET"])

    async def test_http_failure_falls_back_to_target_create_target(self) -> None:
        client = CdpClient(9333)
        existing = _target("OLD", "https://chat.deepseek.com/", title="DeepSeek")
        created = _target("NEW3", "https://chat.deepseek.com/", title="DeepSeek")
        http = _FakeHttp(lambda method, _url: _FakeResponse(500, None))

        session = mock.MagicMock()
        session.send = mock.AsyncMock(return_value={"targetId": "NEW3"})
        client.list_targets = mock.AsyncMock(side_effect=[[existing], [existing, created]])
        client.connect_tab = mock.AsyncMock(return_value=session)
        with mock.patch.object(CdpClient, "_ensure", mock.AsyncMock(return_value=http)):
            target = await client.create_tab("https://chat.deepseek.com/")
        self.assertEqual(target.id, "NEW3")
        session.send.assert_awaited_once_with(
            "Target.createTarget", {"url": "https://chat.deepseek.com/"})

    async def test_no_page_target_raises_unreachable(self) -> None:
        client = CdpClient(9333)
        http = _FakeHttp(lambda method, _url: _FakeResponse(500, None))
        client.list_targets = mock.AsyncMock(return_value=[])
        with mock.patch.object(CdpClient, "_ensure", mock.AsyncMock(return_value=http)):
            with self.assertRaises(CdpError) as caught:
                await client.create_tab("https://chat.deepseek.com/")
        self.assertEqual(caught.exception.code, "E_CDP_UNREACHABLE")


# --------------------------------------------------------------------------- #
# 2. 网页 AI：临时 URL / 复用同对话 / 自动建页 / baseline_hash
# --------------------------------------------------------------------------- #
class _WebSession:
    def __init__(self, *, page=None, focus=None, click=None, scan=None):
        self.page = page if page is not None else {
            "url": "https://chat.deepseek.com/", "title": "DeepSeek", "text": ""}
        self.focus = focus if focus is not None else {
            "found": True, "selector": "textarea#chat-input", "tag": "TEXTAREA"}
        self.click = click if click is not None else {
            "clicked": True, "selector": "div[aria-label='发送']"}
        self.scan = scan if scan is not None else {
            "url": "https://chat.deepseek.com/", "title": "DeepSeek",
            "text": "", "pre_texts": []}
        self.sent: list = []
        self.navigated: list = []

    async def navigate(self, url, *, wait_load=True, timeout=20.0):
        self.navigated.append(url)
        return {}

    async def eval_js(self, expression, *, await_promise=True, timeout=15.0,
                      user_gesture=False):
        text = str(expression)
        if "pre_texts" in text:
            return dict(self.scan)
        if "isContentEditable" in text:
            return dict(self.focus)
        if "const usable" in text:
            return dict(self.click)
        if "location.href" in text and "document.title" in text:
            return dict(self.page)
        return None

    async def send(self, method, params=None, timeout=15.0):
        self.sent.append((str(method), dict(params or {})))
        return {}


class _WebClient:
    def __init__(self, targets=None, session=None):
        self.targets = list(targets or [])
        self.session = session or _WebSession()
        self.created: list = []
        self.connected: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    async def list_targets(self):
        return list(self.targets)

    async def create_tab(self, url="about:blank"):
        self.created.append(url)
        target = CdpTarget(id="NEW", target_type="page", title="", url=url,
                           ws_url="ws://127.0.0.1:9333/devtools/page/NEW")
        self.targets.append(target)
        return target

    async def connect_tab(self, target):
        self.connected.append(target)
        return self.session


class WebAiSendTests(unittest.IsolatedAsyncioTestCase):
    def test_builtin_presets_carry_ephemeral_metadata(self) -> None:
        by_id = {item["id"]: item for item in ai.BUILTIN_WEB_AI_PRESETS}
        self.assertEqual(by_id["chatgpt"]["temp_url"],
                         "https://chatgpt.com/?temporary-chat=true")
        self.assertEqual(by_id["chatgpt"]["temp_mode"], "url_temp")
        self.assertEqual(by_id["claude"]["temp_url"], "https://claude.ai/new?incognito")
        self.assertEqual(by_id["claude"]["temp_mode"], "url_temp")
        for site_id in ("deepseek", "kimi", "perplexity", "metaso"):
            self.assertEqual(by_id[site_id]["temp_url"], "", site_id)
            self.assertEqual(by_id[site_id]["temp_mode"], "reuse_tab", site_id)
        self.assertEqual(by_id["gemini"]["temp_mode"], "click_temp")
        self.assertTrue(by_id["metaso"]["no_login_hint"])
        self.assertTrue(by_id["perplexity"]["no_login_hint"])
        self.assertFalse(by_id["deepseek"]["no_login_hint"])

    async def test_missing_tab_is_auto_created(self) -> None:
        client = _WebClient(targets=[])
        result = await cdp.send_prompt_to_web_ai(
            "deepseek", "hello", cdp_factory=lambda _port: client, sleep_fn=_instant)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["created_tab"])
        self.assertEqual(result["target_id"], "NEW")
        self.assertEqual(client.created, ["https://chat.deepseek.com/"])

    async def test_chatgpt_and_claude_use_temp_url_when_ephemeral(self) -> None:
        for site_id, base, expected in (
            ("chatgpt", "https://chatgpt.com/", "https://chatgpt.com/?temporary-chat=true"),
            ("claude", "https://claude.ai/", "https://claude.ai/new?incognito"),
        ):
            target = _target("T1", base, title=site_id)
            client = _WebClient(targets=[target])
            result = await cdp.send_prompt_to_web_ai(
                site_id, "hello", cdp_factory=lambda _port: client, sleep_fn=_instant)
            self.assertTrue(result["ok"], result)
            self.assertEqual(client.session.navigated, [expected], site_id)
            self.assertTrue(result["ephemeral"])

    async def test_ephemeral_false_navigates_to_base_url(self) -> None:
        target = _target("T1", "https://chatgpt.com/", title="ChatGPT")
        client = _WebClient(targets=[target])
        result = await cdp.send_prompt_to_web_ai(
            "chatgpt", "hello", ephemeral=False, cdp_factory=lambda _port: client,
            sleep_fn=_instant)
        self.assertTrue(result["ok"], result)
        self.assertEqual(client.session.navigated, ["https://chatgpt.com/"])
        self.assertFalse(result["ephemeral"])

    async def test_deepseek_reuses_same_tab_and_records_baseline_hash(self) -> None:
        session = _WebSession(scan={
            "url": "https://chat.deepseek.com/", "title": "DeepSeek",
            "text": OLD_TEXT, "pre_texts": [OLD_TEXT]})
        client = _WebClient(targets=[_target("T1")], session=session)
        expected = cdp.analyze_capture_scan({
            "url": "https://chat.deepseek.com/", "title": "DeepSeek",
            "text": OLD_TEXT, "pre_texts": [OLD_TEXT]})["content_hash"]
        result = await cdp.send_prompt_to_web_ai(
            "deepseek", "hello", cdp_factory=lambda _port: client, sleep_fn=_instant)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["reused_tab"])
        self.assertEqual(session.navigated, [])
        self.assertEqual(result["baseline_hash"], expected)
        self.assertEqual(len(expected), 64)


class _FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += float(seconds)


class _DummyStore:
    pass


def _captured_text(text: str) -> dict:
    return {"status": "captured", "raw_text": text, "has_end_marker": True,
            "url": "https://chat.deepseek.com/"}


class BaselineHashWatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_answer_matching_baseline_hash_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            params = SearchParams(query="deep learning")
            sequence = [
                _captured_text(OLD_TEXT), _captured_text(OLD_TEXT),
                _captured_text(NEW_TEXT), _captured_text(NEW_TEXT),
            ]
            calls = {"capture": 0, "verify": []}

            async def capture(**_kw):
                index = min(calls["capture"], len(sequence) - 1)
                calls["capture"] += 1
                return dict(sequence[index])

            def verify(parsed, params, *, store=None, settings=None, http_get=None,
                       http_get_json=None, **_kw):
                calls["verify"].append(parsed)
                return {"session_id": "sess-new", "summary": parsed.get("summary"),
                        "cnki_query": parsed.get("cnki_query"), "stats": {"items": 1}}

            old_hash = cdp.analyze_capture_scan({
                "url": "https://chat.deepseek.com/", "title": "DeepSeek",
                "text": OLD_TEXT, "pre_texts": []})["content_hash"]
            clock = _FakeClock()
            manager = WebAiWatchManager(
                root, site="deepseek", params=params, store=_DummyStore(),
                capture_fn=capture, verify_fn=verify, sleep_fn=clock.sleep,
                clock_fn=clock, poll_seconds=2.0, stable_gap_seconds=1.5,
                max_wait_seconds=300.0)
            manager.start(site="deepseek", params=params, baseline_hash=old_hash)
            final = await manager.wait(timeout=5.0)
            self.assertEqual(final["status"], "imported")
            self.assertEqual(final["session_id"], "sess-new")
            self.assertGreaterEqual(calls["capture"], 4)
            self.assertEqual(len(calls["verify"]), 1)
            self.assertEqual(calls["verify"][0]["items"][0]["title"], "New Paper")


# --------------------------------------------------------------------------- #
# 3. 中国期刊 DOI / 知网识别规则
# --------------------------------------------------------------------------- #
class CnJournalDoiTests(unittest.TestCase):
    def test_is_cn_journal_doi_recognises_chinese_journal_dois(self) -> None:
        for doi in (DOI_CNKI, DOI_JSSN, DOI_CNKI.upper(),
                    "https://doi.org/" + DOI_CNKI, "doi:" + DOI_JSSN,
                    "10.3969/j.issn.1008-9209.2024.12.161"):
            self.assertTrue(is_cn_journal_doi(doi), doi)
        for doi in ("10.1016/j.cell.2024.01.001", "10.1186/s12859-024-0001-1",
                    "10.1038/nature14539", "", None):
            self.assertFalse(is_cn_journal_doi(doi), doi)

    def test_exporter_maps_chinese_dois_and_titles_to_cnki(self) -> None:
        self.assertEqual(classify_publisher_hint(DOI_CNKI), "cnki")
        self.assertEqual(classify_publisher_hint(DOI_JSSN), "cnki")
        self.assertEqual(classify_publisher_hint("10.1016/j.cell.2024.01.001"), "elsevier")
        self.assertEqual(classify_publisher_hint("10.1038/nature14539"), "nature")
        self.assertEqual(classify_publisher_hint(""), "unknown")
        self.assertEqual(classify_publisher_hint("10.9999/whatever"), "unknown")

        self.assertEqual(publisher_hint_for(doi=DOI_CNKI, external_ids={}), "cnki")
        self.assertEqual(publisher_hint_for(
            doi=None, external_ids={}, title=TITLE_CN, language="zh"), "cnki")
        self.assertEqual(publisher_hint_for(
            doi=None, external_ids={}, title="Deep learning", language="en"), "unknown")
        self.assertEqual(publisher_hint_for(
            doi=None, external_ids={}, title=TITLE_CN, language="zh"), "cnki")

    def test_is_cnki_candidate_item_accepts_doi_evidence_and_rejects_foreign(self) -> None:
        self.assertTrue(is_cnki_candidate_item({"title": "English Paper", "doi": DOI_CNKI}))
        self.assertTrue(is_cnki_candidate_item({"title": "English Paper", "doi": DOI_JSSN}))
        self.assertTrue(is_cnki_candidate_item({"title": TITLE_CN, "language": "zh"}))
        self.assertTrue(is_cnki_candidate_item({"publisher_hint": "cnki"}))
        self.assertTrue(is_cnki_candidate_item(
            {"title": TITLE_CN, "doi": "10.1016/j.cell.2024.01.001",
             "publisher_hint": "elsevier"}) is False)
        self.assertFalse(is_cnki_candidate_item({
            "title": "Deep learning", "doi": "10.1038/nature14539",
            "publisher_hint": "nature"}))
        self.assertFalse(is_cnki_candidate_item({"title": "Deep learning"}))
        self.assertFalse(is_cnki_candidate_item(None))


# --------------------------------------------------------------------------- #
# 4. CnkiStage3Manager：DOI 优先定位 / 自动建页 / 接受知网 DOI 候选
# --------------------------------------------------------------------------- #
class _RowsSession:
    """只回应知网检索页诊断与结果行；详情页没有 PDF 按钮。"""

    def __init__(self, rows):
        self.rows = list(rows)
        self.navigated: list = []
        self.evals: list = []

    async def navigate(self, url, *, timeout=20.0):
        self.navigated.append(url)
        return {}

    async def eval_js(self, expression, *, await_promise=True, timeout=15.0):
        text = str(expression)
        self.evals.append(text)
        if "LM_CNKI_DIAG" in text:
            return {"has_result_rows": True, "result_row_count": len(self.rows),
                    "has_visible_overlay": False}
        if "LM_CNKI_ROWS" in text:
            return list(self.rows)
        if "LM_CNKI_BUTTONS" in text:
            return {"pdf": None, "caj": None}
        return {}


class Stage3CnkiLocateTests(unittest.IsolatedAsyncioTestCase):
    async def test_english_title_with_cn_doi_locates_by_doi_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager = CnkiStage3Manager(Path(tmp), config=PortableConfig(),
                                        sleep_fn=_instant)
            row = {"title": "English Paper", "authors": "", "source": "",
                   "year": "2025", "url": DETAIL_URL, "doi": DOI_CNKI}
            session = _RowsSession([row])
            match = await manager._locate(session, {
                "title": "English Paper", "doi": DOI_CNKI,
                "first_author_family": "Zhang"})
            self.assertIsNotNone(match)
            self.assertEqual(match["url"], DETAIL_URL)
            self.assertEqual(session.navigated[0],
                             cnki_search_url(DOI_CNKI, korder="DOI"))

    async def test_chinese_title_still_locates_by_title(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager = CnkiStage3Manager(Path(tmp), config=PortableConfig(),
                                        sleep_fn=_instant)
            row = {"title": TITLE_CN, "authors": "张三", "source": "",
                   "year": "2024", "url": DETAIL_URL}
            session = _RowsSession([row])
            match = await manager._locate(session, {
                "title": TITLE_CN, "doi": DOI_CNKI, "first_author_family": "张三"})
            self.assertIsNotNone(match)
            self.assertEqual(session.navigated[0], cnki_search_url(TITLE_CN))


class _Stage3CdpClient:
    def __init__(self, session):
        self.session = session
        self.created: list = []
        self.connected: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    async def list_targets(self):
        return []

    async def create_tab(self, url="about:blank"):
        self.created.append(url)
        target = _target("NEW", url, title="中国知网")
        return target

    async def connect_tab(self, target):
        self.connected.append(target)
        return self.session


class Stage3CnkiDbTests(unittest.IsolatedAsyncioTestCase):
    async def test_cn_doi_items_are_accepted_and_missing_tab_is_auto_created(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "portable"
            root.mkdir()
            lib_dir = base / "lib-cn"
            lib_dir.mkdir()
            paths = init_portable_root(root)
            config = PortableConfig()
            save_config(paths, config)

            database = Database(root)
            try:
                database.register_library("lib-cn", "中文库", str(lib_dir))
                job_id = database.create_job("lib-cn", "stage2")
                for index, (title, doi, language) in enumerate((
                    (TITLE_CN, DOI_CNKI, "zh"),
                    ("English Paper on Crop Breeding", DOI_JSSN, "zh"),
                )):
                    record = BibRecord(
                        title=title, authors=("张三",), first_author_family="张三",
                        year=2024, doi=doi, language=language,
                        confirmation_status="confirmed", decided_by="auto", tier="A")
                    database.upsert_work(
                        doi=record.doi, kind=record.kind, title=record.title,
                        first_author_family=record.first_author_family,
                        year=record.year, bib=record.to_dict(),
                        external_ids=record.db_external_ids(), language=language)
                    database.add_job_item(job_id, record.item_key, source="stage2")
            finally:
                database.close()

            session = _RowsSession([{"title": TITLE_CN, "authors": "张三",
                                     "source": "", "year": "2024",
                                     "url": DETAIL_URL}])
            client = _Stage3CdpClient(session)
            manager = CnkiStage3Manager(
                root, config=config, cdp_factory=lambda _port: client,
                sleep_fn=_instant)
            try:
                snap = await manager.start(job_id=job_id)
                self.assertEqual(snap["total"], 2)
                for _ in range(200):
                    if manager.state not in ("RUNNING", "PAUSED", "PAUSED_NEED_HUMAN"):
                        break
                    await asyncio.sleep(0)
                final = manager.snapshot()
                self.assertNotEqual(final["state"], "ERROR", final)
                self.assertEqual(final["total"], 2)
                self.assertTrue(client.created, "无标签页时必须自动 create_tab")
                self.assertTrue(client.created[0].startswith(cdp.CNKI_SEARCH_URL))
            finally:
                await manager.aclose()


# --------------------------------------------------------------------------- #
# 5. HTTP API：E_CDP_UNREACHABLE 自动拉起 Chrome 并重试
# --------------------------------------------------------------------------- #
class _UnreachableClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    async def list_targets(self):
        raise CdpError("E_CDP_UNREACHABLE", "Chrome :9333 暂未启动")


class SearchApiAutoLaunchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "portable"
        self.root.mkdir()
        paths = init_portable_root(self.root)
        self.config = PortableConfig()
        save_config(paths, self.config)
        self._runners: list = []
        self._session: ClientSession | None = None

    async def asyncTearDown(self) -> None:
        if self._session is not None:
            await self._session.close()
        for runner in self._runners:
            await runner.cleanup()
        await asyncio.sleep(0)
        self._tmp.cleanup()

    async def _serve(self, url, **kwargs):
        app = web.Application()
        search_api.add_routes(app, self.root, config_getter=lambda: self.config, **kwargs)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self._runners.append(runner)
        if self._session is None:
            self._session = ClientSession()
        port = runner.addresses[0][1]
        return "http://127.0.0.1:%d%s" % (port, url)

    async def test_web_ai_send_launches_chrome_then_retries_once(self) -> None:
        state = {"open": False, "launched": [], "calls": 0}
        session = _WebSession()
        good = _WebClient(targets=[_target("T1")], session=session)

        def factory(_port):
            state["calls"] += 1
            if state["calls"] == 1:
                return _UnreachableClient()
            return good

        def launcher(port):
            state["launched"].append(port)
            state["open"] = True
            return {"ok": True}

        url = await self._serve(
            "/api/discover/search/web-ai/send", cdp_factory=factory,
            chrome_launcher=launcher, port_probe=lambda _port: state["open"],
            sleep_fn=_instant)
        async with self._session.post(url, json={
            "site_id": "deepseek", "prompt": "hello", "auto_send": False,
            "watch": False}) as response:
            status = response.status
            body = await response.json()
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"), body)
        self.assertTrue(body.get("chrome_launched"))
        self.assertEqual(state["launched"], [9333])
        self.assertEqual(state["calls"], 2)
        self.assertEqual(body["send"]["status"], "filled")

    async def test_web_ai_send_reports_when_chrome_cannot_start(self) -> None:
        state = {"launched": [], "calls": 0}

        def factory(_port):
            state["calls"] += 1
            return _UnreachableClient()

        def launcher(port):
            state["launched"].append(port)
            return {"ok": True}

        url = await self._serve(
            "/api/discover/search/web-ai/send", cdp_factory=factory,
            chrome_launcher=launcher, port_probe=lambda _port: False,
            sleep_fn=_instant)
        async with self._session.post(url, json={
            "site_id": "deepseek", "prompt": "hello", "auto_send": False,
            "watch": False}) as response:
            status = response.status
            body = await response.json()
        self.assertEqual(status, 502, body)
        self.assertFalse(body.get("chrome_launched"))
        self.assertEqual(state["launched"], [9333])
        self.assertEqual(state["calls"], 1)
        self.assertIn("自动拉起", body["detail"])

    async def test_open_cnki_launches_chrome_then_retries(self) -> None:
        state = {"open": False, "launched": [], "calls": 0}
        session = _WebSession()
        good = _WebClient(targets=[_target("T1", "about:blank")], session=session)

        def factory(_port):
            state["calls"] += 1
            if state["calls"] == 1:
                return _UnreachableClient()
            return good

        def launcher(port):
            state["launched"].append(port)
            state["open"] = True
            return {"ok": True}

        url = await self._serve(
            "/api/discover/search/open-cnki", cdp_factory=factory,
            chrome_launcher=launcher, port_probe=lambda _port: state["open"],
            sleep_fn=_instant)
        async with self._session.post(url, json={"cnki_query": "SU='deep learning'"}) as response:
            status = response.status
            body = await response.json()
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get("ok"), body)
        self.assertTrue(body.get("chrome_launched"))
        self.assertEqual(state["launched"], [9333])
        self.assertTrue(session.navigated and "kw=" in session.navigated[0])


# --------------------------------------------------------------------------- #
# 6. 前端 UI 契约、i18n 与行数天花板
# --------------------------------------------------------------------------- #
class FrontendContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.box = _read(DISCOVER / "SearchAiCollabBox.tsx")
        cls.hook = _read(DISCOVER / "useDiscoverSearchWebAi.ts")
        cls.panel = _read(DISCOVER / "DiscoverSearchPanel.tsx")
        cls.model = _read(DISCOVER / "searchModel.ts")
        cls.types = _read(UI / "types" / "discover.ts")
        cls.work_key = _read(UI / "lib" / "workKey.ts")
        cls.use_cnki = _read(ACQUIRE / "useStage3Cnki.ts")
        cls.stage3_panel = _read(ACQUIRE / "Stage3Panel.tsx")
        cls.cnki_panel = _read(ACQUIRE / "Stage3CnkiPanel.tsx")
        cls.acquire = _read(PAGES / "AcquirePage.tsx")

    def test_web_ai_ephemeral_toggle_labels_and_retry_button(self) -> None:
        for token in (
            "t(\"临时/复用对话\")", "c.ephemeral", "c.setEphemeral",
            "siteFeatureSuffix", "t(\"（临时对话）\")", "t(\"（免登可用）\")",
            "t(\"（复用同对话）\")", "t(\"已完成登录/验证，重试发送\")",
            "void c.sendToWebAi()", "need_human", "captcha_required",
        ):
            self.assertIn(token, self.box, token)
        self.assertIn("const [ephemeral, setEphemeral] = useState(true);", self.hook)
        self.assertIn("auto_send: autoSend, watch: true, ephemeral", self.hook)
        self.assertIn("ephemeral,", self.hook)
        self.assertIn("setEphemeral,", self.hook)
        preset = self.types.split("export interface WebAiPreset {", 1)[1].split("\n}", 1)[0]
        for field in ("temp_url?: string;", "temp_mode?: string;", "no_login_hint?: boolean;"):
            self.assertIn(field, preset)

    def test_outer_error_is_deduplicated_when_ai_box_shows_it(self) -> None:
        self.assertIn('c.error && !(c.engineMode === "ai" && c.aiStatus === "error"',
                      self.panel)
        self.assertIn('c.error === (c.aiDetail || t("网页 AI 抓取失败"))', self.panel)
        self.assertIn('search-ai-status is-error', self.panel)
        self.assertIn("c.aiStatus !== \"idle\"", self.box)

    def test_stage3_cnki_sends_selected_job_item_ids_and_shows_local_error(self) -> None:
        for token in ("cnkiError", "setCnkiError(message)",
                      "job_item_ids: jobItemIds && jobItemIds.length ? jobItemIds : undefined",
                      "setCnkiError(\"\")"):
            self.assertIn(token, self.use_cnki, token)
        for token in ("cnkiError={cnkiError}", "cnkiCandidates",
                      "dismissSelected.has(id)", "void startStage3Cnki(picked.length ? picked : undefined);"):
            self.assertIn(token, self.stage3_panel, token)
        self.assertIn("startStage3Cnki: (jobItemIds?: number[]) => Promise<unknown>;",
                      self.stage3_panel)
        for token in ("cnkiError?: string;", "cnkiError", 't("知网批量下载失败")',
                      'className="search-ai-status is-error"'):
            self.assertIn(token, self.cnki_panel, token)
        self.assertIn("cnkiError={cnkiError}", self.acquire)
        self.assertIn("isCnkiCandidateItem(item)", self.acquire)

    def test_work_key_aligns_with_backend_cnki_candidate_rules(self) -> None:
        for token in ("isCnJournalDoi", "CN_JOURNAL_DOI_MARKERS", "CN_DOI_PREFIXES",
                      "10.13907/", "10.3785/", "j.cnki.", "j.issn.",
                      "doi && isCnJournalDoi(doi)", "hint === \"\" || hint === \"unknown\" || hint === \"cnki\"",
                      "uris", "cnki.net"):
            if token == "uris":
                self.assertIn("urls", self.work_key)
                continue
            self.assertIn(token, self.work_key, token)

    def test_i18n_has_new_keys_once_and_no_missing_or_duplicates(self) -> None:
        en = _read(EN)
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', en, re.MULTILINE)
        for key in (
            "知网批量下载失败", "（临时对话）", "（免登可用）", "（复用同对话）",
            "临时/复用对话", "已完成登录/验证，重试发送",
            "勾选后 ChatGPT/Claude 自动进入临时无痕对话，其余站点复用同一对话避免历史越攒越多",
        ):
            with self.subTest(key=key):
                self.assertEqual(keys.count(key), 1, key)
        cjk = re.compile(r"[\u4e00-\u9fff]")
        pattern = re.compile(r"""\bt\(\s*"((?:[^"\\]|\\.)*)"\s*[,)]""")
        used: set[str] = set()
        for base, dirs, names in os.walk(UI):
            dirs[:] = [name for name in dirs if name != "node_modules"]
            for name in names:
                if not name.endswith((".tsx", ".ts")) or name == "en.ts":
                    continue
                for match in pattern.finditer(_read(Path(base) / name)):
                    if cjk.search(match.group(1)):
                        used.add(match.group(1))
        self.assertEqual(sorted(key for key in used if key not in set(keys)), [])
        self.assertEqual(sorted({key for key in keys if keys.count(key) > 1}), [])

    def test_line_ceilings_and_css_budgets(self) -> None:
        self.assertLessEqual(_lines(PAGES / "DiscoverPage.tsx"), 1250)
        self.assertLessEqual(_lines(PAGES / "AcquirePage.tsx"), 1150)
        for path in (
            DISCOVER / "DiscoverSearchPanel.tsx", DISCOVER / "SearchAiCollabBox.tsx",
            DISCOVER / "useDiscoverSearch.ts", DISCOVER / "useDiscoverSearchWebAi.ts",
            DISCOVER / "searchModel.ts", ACQUIRE / "useStage3Cnki.ts",
            ACQUIRE / "Stage3Panel.tsx", ACQUIRE / "Stage3CnkiPanel.tsx",
            UI / "lib" / "workKey.ts",
            SRC / "litman" / "discovery" / "search_web_cdp.py",
            SRC / "litman" / "discovery" / "search_ai.py",
            SRC / "litman" / "server" / "search_api.py",
        ):
            with self.subTest(path=path.name):
                ceiling = 450 if path.name in ("search_web_cdp.py", "search_ai.py") else (
                    400 if path.name == "search_api.py" else 800)
                self.assertLessEqual(_lines(path), ceiling, "%s 超出 %d 行" % (path.name, ceiling))
        self.assertLessEqual(_lines(STYLES / "search.css"), 350)
        for path in sorted(STYLES.glob("*.css")):
            with self.subTest(sheet=path.name):
                ceiling = 500 if path.name == "fluent.css" else 700
                self.assertLess(_lines(path), ceiling, "%s 超出 %d 行" % (path.name, ceiling))
        self.assertNotIn("<h1", self.panel)
        self.assertNotIn("<h1", self.box)


if __name__ == "__main__":
    unittest.main()
