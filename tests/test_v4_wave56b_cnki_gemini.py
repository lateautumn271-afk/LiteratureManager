"""V4.5 Wave 56B：知网空白检索页自动提交 + Gemini 原生临时对话（click_temp）。

全程离线：不发起真实网络、不连真实 Chrome、不写个人目录。

覆盖：
1. ``cnki_search_url(..., korder="DOI")`` 生成 ``korder=DOI&kw=...``，默认 URL 不变；
2. 知网检索页首次为空白（只有搜索框）时，``_wait_for_render`` 在第 2 个 tick 后
   自动触发 ``JS_SUBMIT_CNKI_SEARCH`` 点检索按钮，结果行渲染后匹配到详情页；
   按钮没点成时退回 Enter 兜底；``_locate`` 的 DOI 模式走 ``korder=DOI``；
   ``CnkiEnrichManager._enrich_one`` 也复用同一等待/提交逻辑；
3. Gemini ``temp_mode="click_temp"``：``ephemeral=True`` 时检测并点击临时对话按钮
   （侧栏折叠先展开再点），找不到按钮时平滑回退绝不报错；已在临时对话或
   ``ephemeral=False`` 时不点击；
4. 前端站点下拉标注「（临时对话）」覆盖 click_temp、兜底站点元信息、tooltip 与
   en.ts 翻译 0 缺 0 重；行数天花板全绿。
"""
from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from litman.acquisition.cdp_client import CdpTarget  # noqa: E402
from litman.acquisition.cnki_parser import cnki_search_url  # noqa: E402
from litman.acquisition.cnki_tasks import (  # noqa: E402
    CnkiEnrichManager,
    CnkiStage3Manager,
)
from litman.discovery import search_ai as ai  # noqa: E402
from litman.discovery import search_web_cdp as cdp  # noqa: E402
from litman.portable import PortableConfig  # noqa: E402

UI = REPO / "ui" / "src"
PAGES = UI / "pages"
DISCOVER = PAGES / "discover"
STYLES = UI / "styles"
EN = UI / "i18n" / "en.ts"

TITLE_CN = "不同栽培模式对兰州百合生长及土壤性质的影响"
DOI = "10.3785/j.issn.1008-9209.2024.12.161"
DETAIL_URL = "https://kns.cnki.net/kcms2/article/abstract?v=56B&filename=cs56b"
ROW = {"title": TITLE_CN, "authors": "张三", "source": "浙江大学学报",
       "year": "2025", "dbcode": "CJFD", "filename": "cs56b", "url": DETAIL_URL,
       "doi": DOI}


async def _instant(_seconds) -> None:
    return None


def _lines(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 1. cnki_search_url korder=DOI
# --------------------------------------------------------------------------- #
class CnkiSearchUrlTests(unittest.TestCase):
    def test_doi_korder_url_and_default_unchanged(self) -> None:
        self.assertEqual(
            cnki_search_url(DOI, korder="DOI"),
            "https://kns.cnki.net/kns8s/defaultresult/index?korder=DOI&kw=%s" % quote(DOI))
        self.assertTrue(cnki_search_url(DOI, korder="DOI").startswith(
            "https://kns.cnki.net/kns8s/defaultresult/index?korder=DOI&kw="))
        self.assertEqual(
            cnki_search_url("深度学习"),
            "https://kns.cnki.net/kns8s/defaultresult/index?kw=%s" % quote("深度学习"))
        self.assertNotIn("korder", cnki_search_url("深度学习"))


# --------------------------------------------------------------------------- #
# 2. 知网空白检索页自动提交
# --------------------------------------------------------------------------- #
class _BlankSearchSession:
    """初始没有结果行；评估 ``LM_CNKI_SUBMIT`` 后结果行出现（或指定失败）。"""

    def __init__(self, *, submit_result=None, rows=None):
        self.rows = list(rows or [ROW])
        self.visible_rows = False
        self.submitted = False
        self.submit_calls = 0
        self.submit_result = submit_result
        self.navigated: list = []
        self.evals: list = []
        self.sent: list = []
        self.detail_url = ""
        self.detail_calls = 0

    async def navigate(self, url, *, timeout=20.0):
        self.navigated.append(str(url))
        self.visible_rows = False
        self.submitted = False
        return {}

    async def eval_js(self, expression, *, await_promise=True, timeout=15.0,
                      user_gesture=False):
        text = str(expression)
        self.evals.append(text)
        if "LM_CNKI_DIAG" in text:
            return {"url": self.detail_url or "https://kns.cnki.net/kns8s/defaultresult/index",
                    "title": "中国知网", "visible_text": "",
                    "has_result_rows": self.visible_rows,
                    "result_row_count": len(self.rows) if self.visible_rows else 0,
                    "has_visible_overlay": False}
        if "LM_CNKI_ROWS" in text:
            return list(self.rows) if self.visible_rows else []
        if "LM_CNKI_SUBMIT" in text:
            self.submit_calls += 1
            if self.submit_result is None:
                self.submitted = True
                self.visible_rows = True
                return {"submitted": True, "method": "button"}
            return dict(self.submit_result)
        if "LM_CNKI_DETAIL" in text:
            self.detail_calls += 1
            return dict(ROW)
        if "LM_CNKI_BUTTONS" in text:
            return {"pdf": None, "caj": None}
        if "LM_CNKI_BODY" in text:
            return ""
        if "document.title" in text:
            return "中国知网"
        if "location.href" in text:
            return self.detail_url or "https://kns.cnki.net/"
        return {}

    async def send(self, method, params=None, timeout=15.0):
        self.sent.append((str(method), dict(params or {})))
        return {}


class CnkiBlankSearchTests(unittest.IsolatedAsyncioTestCase):
    def _manager(self, root: Path, **kwargs):
        return CnkiStage3Manager(root, config=PortableConfig(), sleep_fn=_instant, **kwargs)

    async def test_wait_for_render_submits_blank_search_then_returns_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = _BlankSearchSession()
            payload, why = await manager._wait_for_render(
                session, "search", submit_query=DOI)
            self.assertEqual(why, "")
            self.assertEqual(session.submit_calls, 1)
            self.assertTrue(payload.get("has_result_rows"))
            self.assertEqual(payload.get("result_row_count"), 1)

    async def test_blank_search_falls_back_to_enter_when_button_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = _BlankSearchSession(submit_result={"submitted": False, "method": "none"})
            _payload, why = await manager._wait_for_render(
                session, "search", submit_query=DOI, timeout=0.75)
            self.assertEqual(why, "timeout")
            self.assertEqual(session.submit_calls, 1)
            self.assertEqual([name for name, _params in session.sent],
                             ["Input.dispatchKeyEvent", "Input.dispatchKeyEvent"])

    async def test_locate_doi_mode_uses_korder_and_auto_submits_blank_page(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            manager = self._manager(Path(tmp))
            session = _BlankSearchSession()
            match = await manager._locate(session, {
                "title": "Effects of Cultivation Patterns on Lily Growth",
                "doi": DOI, "first_author_family": "Zhang"})
            self.assertIsNotNone(match)
            self.assertEqual(match["url"], DETAIL_URL)
            self.assertEqual(session.navigated[0], cnki_search_url(DOI, korder="DOI"))
            self.assertIn("korder=DOI&kw=", session.navigated[0])
            self.assertEqual(session.submit_calls, 1)

    async def test_enrich_one_reuses_wait_for_render_and_auto_submits(self) -> None:
        class _Store:
            def __init__(self):
                self.updates: list = []

            def update_row(self, session_id, row_id, patch):
                self.updates.append((session_id, row_id, patch))

        with tempfile.TemporaryDirectory() as tmp:
            store = _Store()
            manager = CnkiEnrichManager(Path(tmp), config=PortableConfig(),
                                        store=store, sleep_fn=_instant)
            manager.session_id = "sess-56b"
            session = _BlankSearchSession()
            record = {"row_id": "row-1", "title": TITLE_CN, "authors": ["张三"],
                      "language": "zh", "confirmation_status": "review"}
            outcome = await manager._enrich_one(session, record)
            self.assertEqual(outcome, "ok")
            self.assertEqual(session.submit_calls, 1)
            self.assertEqual(session.navigated[0], cnki_search_url(TITLE_CN))
            self.assertEqual(len(store.updates), 1)
            self.assertEqual(store.updates[0][1], "row-1")


# --------------------------------------------------------------------------- #
# 3. Gemini 原生临时对话 click_temp
# --------------------------------------------------------------------------- #
def _target(target_id="G1", url="https://gemini.google.com/app", title="Gemini"):
    return CdpTarget(id=target_id, target_type="page", title=title, url=url,
                     ws_url="ws://127.0.0.1:9333/devtools/page/" + target_id)


class _GeminiSession:
    """模拟 Gemini 页面：侧栏初始折叠，展开后才能看到/点中临时对话按钮。"""

    def __init__(self, *, sidebar_open=False, temp_present=True, temp_active=False):
        self.sidebar_open = sidebar_open
        self.temp_present = temp_present
        self.temp_active = temp_active
        self.events: list = []
        self.focus_calls = 0
        self.inserted: list = []
        self.sent: list = []
        self.navigated: list = []

    async def navigate(self, url, *, wait_load=True, timeout=20.0):
        self.navigated.append(url)
        return {}

    async def eval_js(self, expression, *, await_promise=True, timeout=15.0,
                      user_gesture=False):
        text = str(expression)
        if "LM_WEB_AI_TEMP_STATE" in text:
            self.events.append("temp_state")
            return {"active": self.temp_active}
        if "LM_WEB_AI_TEMP_CLICK" in text:
            if "Main menu" in text or "主菜单" in text or 'aria-label*="菜单"' in text:
                self.events.append("sidebar_click")
                self.sidebar_open = True
                return {"clicked": True, "selector": 'button[aria-label*="Main menu" i]'}
            self.events.append("temp_click")
            if self.temp_present and self.sidebar_open:
                self.temp_active = True
                return {"clicked": True,
                        "selector": '[aria-label*="Temporary chat" i]'}
            return {"clicked": False, "selector": ""}
        if "isContentEditable" in text:
            self.focus_calls += 1
            self.events.append("focus")
            return {"found": True, "selector": "div.ql-editor[contenteditable='true']",
                    "tag": "DIV"}
        if "pre_texts" in text:
            self.events.append("scan")
            return {"url": "https://gemini.google.com/app", "title": "Gemini",
                    "text": "", "pre_texts": []}
        if "const usable" in text:
            self.events.append("send_click")
            return {"clicked": True, "selector": "button[aria-label*='Send']"}
        if "location.href" in text and "document.title" in text:
            return {"url": "https://gemini.google.com/app", "title": "Gemini", "text": ""}
        return {}

    async def send(self, method, params=None, timeout=15.0):
        self.sent.append((str(method), dict(params or {})))
        if method == "Input.insertText":
            self.inserted.append((params or {}).get("text"))
        return {}


class _GeminiClient:
    def __init__(self, session):
        self.session = session
        self.created: list = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    async def list_targets(self):
        return [_target()]

    async def create_tab(self, url="about:blank"):
        self.created.append(url)
        return _target("NEW", url)

    async def connect_tab(self, target):
        return self.session


class GeminiClickTempTests(unittest.IsolatedAsyncioTestCase):
    def test_gemini_preset_uses_click_temp_with_selector_lists(self) -> None:
        by_id = {item["id"]: item for item in ai.BUILTIN_WEB_AI_PRESETS}
        gemini = by_id["gemini"]
        self.assertEqual(gemini["temp_mode"], "click_temp")
        self.assertEqual(gemini["temp_url"], "")
        self.assertTrue(any("Temporary chat" in s for s in gemini["temp_selectors"]))
        self.assertTrue(any("临时对话" in s for s in gemini["temp_selectors"]))
        self.assertTrue(any("Main menu" in s
                            for s in gemini["sidebar_toggle_selectors"]))
        self.assertTrue(any("主菜单" in s
                            for s in gemini["sidebar_toggle_selectors"]))

    async def _send(self, session, **kwargs):
        client = _GeminiClient(session)
        result = await cdp.send_prompt_to_web_ai(
            "gemini", "hello", cdp_factory=lambda _port: client,
            sleep_fn=_instant, **kwargs)
        return result, client

    async def test_click_temp_opens_sidebar_then_clicks_and_refocuses(self) -> None:
        session = _GeminiSession(sidebar_open=False, temp_present=True)
        result, client = await self._send(session)
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["temp_clicked"])
        self.assertTrue(session.temp_active)
        self.assertEqual(session.events[:4],
                         ["focus", "temp_state", "temp_click", "sidebar_click"])
        self.assertEqual(session.events[4], "temp_click")
        self.assertGreaterEqual(session.focus_calls, 2, "切进临时对话后需重新聚焦输入框")
        self.assertEqual(session.inserted, ["hello"])
        self.assertEqual(session.navigated, [])
        self.assertEqual(client.created, [])
        self.assertEqual(result["status"], "sent")

    async def test_missing_temp_button_falls_back_smoothly(self) -> None:
        session = _GeminiSession(sidebar_open=False, temp_present=False)
        result, _client = await self._send(session)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["temp_clicked"])
        self.assertEqual(result["status"], "sent")
        self.assertEqual(session.events.count("temp_click"), 2)
        self.assertEqual(session.events.count("sidebar_click"), 1)
        self.assertEqual(session.inserted, ["hello"])
        self.assertNotIn("error", result)

    async def test_already_in_temp_chat_skips_clicking(self) -> None:
        session = _GeminiSession(sidebar_open=True, temp_active=True)
        result, _client = await self._send(session)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["temp_clicked"])
        self.assertNotIn("temp_click", session.events)
        self.assertNotIn("sidebar_click", session.events)
        self.assertEqual(session.inserted, ["hello"])

    async def test_ephemeral_false_never_enters_temp_chat(self) -> None:
        session = _GeminiSession(sidebar_open=True, temp_present=True)
        result, _client = await self._send(session, ephemeral=False)
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["temp_clicked"])
        self.assertNotIn("temp_state", session.events)
        self.assertNotIn("temp_click", session.events)
        self.assertEqual(session.inserted, ["hello"])


# --------------------------------------------------------------------------- #
# 4. 前端契约、i18n 与行数天花板
# --------------------------------------------------------------------------- #
class FrontendAndI18nTests(unittest.TestCase):
    def test_gemini_click_temp_ui_labels_and_fallback(self) -> None:
        box = _read(DISCOVER / "SearchAiCollabBox.tsx")
        model = _read(DISCOVER / "searchModel.ts")
        types = _read(UI / "types" / "discover.ts")
        self.assertIn('site.temp_mode === "url_temp" || site.temp_mode === "click_temp"', box)
        self.assertIn('t("（临时对话）")', box)
        self.assertIn(
            't("勾选后 ChatGPT/Claude/Gemini 自动进入临时对话（Gemini 自动点击临时对话按钮），其余站点复用同一对话避免历史越攒越多")',
            box)
        self.assertIn('gemini: { temp_mode: "click_temp" }', model)
        self.assertIn("temp_selectors?: string[];", types)
        self.assertIn("sidebar_toggle_selectors?: string[];", types)

    def test_en_has_gemini_tooltip_once_with_translation(self) -> None:
        en = _read(EN)
        key = "勾选后 ChatGPT/Claude/Gemini 自动进入临时对话（Gemini 自动点击临时对话按钮），其余站点复用同一对话避免历史越攒越多"
        self.assertEqual(en.count('"%s"' % key), 1)
        keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', en, re.MULTILINE)
        self.assertEqual(keys.count(key), 1)
        self.assertEqual(sorted({k for k in keys if keys.count(k) > 1}), [])

    def test_i18n_used_cjk_keys_all_present(self) -> None:
        en = _read(EN)
        keys = set(re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', en, re.MULTILINE))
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
        self.assertEqual(sorted(key for key in used if key not in keys), [])

    def test_line_ceilings(self) -> None:
        self.assertLessEqual(_lines(REPO / "src" / "litman" / "discovery" /
                                    "search_web_cdp.py"), 450)
        self.assertLessEqual(_lines(REPO / "src" / "litman" / "discovery" /
                                    "search_ai.py"), 450)
        self.assertLessEqual(_lines(PAGES / "DiscoverPage.tsx"), 1250)
        self.assertLessEqual(_lines(PAGES / "AcquirePage.tsx"), 1150)
        for path in DISCOVER.glob("*"):
            if path.is_file() and path.suffix in (".ts", ".tsx"):
                with self.subTest(file=path.name):
                    self.assertLessEqual(_lines(path), 800)
        self.assertLessEqual(_lines(STYLES / "search.css"), 350)
        for path in sorted(STYLES.glob("*.css")):
            with self.subTest(css=path.name):
                ceiling = 500 if path.name == "fluent.css" else 700
                self.assertLess(_lines(path), ceiling)


if __name__ == "__main__":
    unittest.main()
