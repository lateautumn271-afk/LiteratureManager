"""V4.5 Wave 54：后端 AI 检索闭环（提示词 / 多级解析 / 网页 AI CDP / HTTP API / MCP 3 工具 / 内置技能）。

全程离线：HTTP 与 CDP 一律走注入的假客户端，测试进程零网络访问。覆盖：

1. 全景提示词协议（五类立场、语言/篇数/质量档位、严禁编造 DOI、本地 Agent 三工具指引）；
2. 多级容错解析（最后一对有效标记 → Markdown 代码块 → 裸 JSON → 截断恢复/DOI → 题录行 → 空）；
3. 七家内置网页 AI 预设与自定义站点校验（拦截 javascript:/file:/凭据/重名）；
4. 网页 AI CDP 桥：Input.insertText 注入、按钮/Enter 自动发送、仅填入、拒绝 9222、空白页导航；
   登录页 / Cloudflare / 验证码红线立即停止并回中文指引（绝不绕过）；
5. 无类名绑定抓回（pre/code + body 扫描、模板块过滤）与 WebAiWatchManager 稳定态自动导入；
6. HTTP API 全路由（presets、prompt、brief/status、quick 同步/异步、history、import-ai、
   web-ai send/capture/status/cancel、open-cnki）与 /api/discover/sessions/{id}/rows 透传；
7. MCP 3 工具（读简报 / L1 快检 / 提交验真）闭环 + 内置技能 frontmatter/skill_sync + 红线守卫；
8. 行数上限：search_ai.py ≤ 450、search_web_cdp.py ≤ 450、search_api.py ≤ 400。
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from aiohttp import ClientSession

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from litman.acquisition.cdp_client import CdpTarget  # noqa: E402
from litman.discovery import search_ai as ai  # noqa: E402
from litman.discovery import search_web_cdp as cdp  # noqa: E402
from litman.discovery.search_engine import SearchParams  # noqa: E402
from litman.discovery.search_web_watch import WebAiWatchManager  # noqa: E402
from litman.mcp import tools as mcp_tools  # noqa: E402
from litman.pipeline.discovery_store import DiscoverySessionStore  # noqa: E402
from litman.portable import (WEB_AI_BUILTIN_IDS, PortableConfig, PortableError,  # noqa: E402
                             init_portable_root, load_config, normalize_web_ai_sites,
                             save_config)
from litman.server.pipeline_manager import PipelineManager  # noqa: E402
from litman.server.skill_sync import (list_bundled_skills,  # noqa: E402
                                     parse_skill_frontmatter)
from litman.server.task_runner import TASKS  # noqa: E402

TOKEN_HEADER = "X-Litman-Token"

DISCOVERY_DIR = SRC / "litman" / "discovery"
SERVER_DIR = SRC / "litman" / "server"
SEARCH_AI = DISCOVERY_DIR / "search_ai.py"
SEARCH_AI_PARSE = DISCOVERY_DIR / "search_ai_parse.py"
SEARCH_WEB_CDP = DISCOVERY_DIR / "search_web_cdp.py"
SEARCH_WEB_WATCH = DISCOVERY_DIR / "search_web_watch.py"
SEARCH_API = SERVER_DIR / "search_api.py"
SEARCH_API_HELPERS = SERVER_DIR / "search_api_helpers.py"
SKILL = REPO / "skills" / "literature-search" / "SKILL.md"

LEAK_PATTERNS = (
    "C:" + "\\" + "Users" + "\\" + "Me" + "teor",
    "C:/" + "Users" + "/" + "Me" + "teor",
    "E:" + "\\" + "Soft" + "wares",
    "F:" + "\\" + "Papers" + "Back",
    "__" + "Matters" + "__",
)

ANSWER_OBJ = {
    "summary": "该领域近十年从表征学习走向基础模型，共识与争议并存。",
    "cnki_query": "SU='deep learning'",
    "items": [{
        "title": "Deep learning", "doi": "10.1038/nature14539",
        "authors": ["Yann LeCun", "Yoshua Bengio", "Geoffrey Hinton"],
        "year": 2015, "journal": "Nature", "stance": "seminal",
        "ai_reason": "领域奠基综述", "ai_quality_flag": "ok", "ai_filter_reason": "",
    }],
}
ANSWER_TEXT = (ai.SEARCH_START_MARKER + "\n"
               + json.dumps(ANSWER_OBJ, ensure_ascii=False) + "\n"
               + ai.SEARCH_END_MARKER)


def _marked(payload) -> str:
    return (ai.SEARCH_START_MARKER + "\n"
            + json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
            + ai.SEARCH_END_MARKER)


def _target(target_id="T1", url="https://chat.deepseek.com/", *,
            title="DeepSeek", target_type="page"):
    return CdpTarget(id=target_id, target_type=target_type, title=title, url=url,
                     ws_url="ws://127.0.0.1:9333/devtools/page/" + target_id)


# --------------------------------------------------------------------------- #
# 假 CDP 客户端（完全离线）
# --------------------------------------------------------------------------- #
class FakeTabSession:
    """按 eval_js 表达式特征分派假结果；记录所有 eval 与 CDP send 调用。"""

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
        self.evals: list = []
        self.navigated: list = []

    async def navigate(self, url, *, wait_load=True, timeout=20.0):
        self.navigated.append(url)
        return {}

    async def eval_js(self, expression, *, await_promise=True, timeout=15.0,
                      user_gesture=False):
        text = str(expression)
        self.evals.append({"expr": text, "user_gesture": bool(user_gesture)})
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


class FakeCdpClient:
    def __init__(self, targets, session):
        self._targets = list(targets)
        self._session = session
        self.connected = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    async def list_targets(self):
        return list(self._targets)

    async def connect_tab(self, target):
        self.connected.append(target)
        return self._session


def _make_cdp(*, targets=None, page=None, focus=None, click=None, scan=None):
    session = FakeTabSession(page=page, focus=focus, click=click, scan=scan)
    target_list = list(targets) if targets is not None else [_target()]
    ports: list = []

    def factory(port):
        ports.append(port)
        return FakeCdpClient(target_list, session)

    return session, ports, factory


# --------------------------------------------------------------------------- #
# 1. 提示词协议
# --------------------------------------------------------------------------- #
class PromptTests(unittest.TestCase):
    def _bundle(self, **kwargs):
        params_kwargs = {key: kwargs.pop(key) for key in (
            "query", "target_count", "language", "quality_tier", "year_from",
            "year_to", "author", "journal") if key in kwargs}
        params_kwargs.setdefault("query", "CRISPR 作物育种")
        return ai.build_panoramic_prompt(SearchParams(**params_kwargs), **kwargs)

    def test_markers_and_return_shape(self):
        bundle = self._bundle(brief_id="sb-fixed-1")
        self.assertEqual(set(bundle), {"prompt", "cnki_query", "start_marker",
                                       "end_marker", "brief_id"})
        self.assertEqual(bundle["start_marker"], ai.SEARCH_START_MARKER)
        self.assertEqual(bundle["end_marker"], ai.SEARCH_END_MARKER)
        self.assertEqual(ai.SEARCH_START_MARKER, "<<<LITMAN_SEARCH_V1>>>")
        self.assertEqual(ai.SEARCH_END_MARKER, "<<<END_LITMAN_SEARCH_V1>>>")
        self.assertEqual(bundle["brief_id"], "sb-fixed-1")
        self.assertTrue(bundle["cnki_query"])
        prompt = bundle["prompt"]
        self.assertEqual(prompt.count(ai.SEARCH_START_MARKER), 1)
        self.assertEqual(prompt.count(ai.SEARCH_END_MARKER), 1)
        self.assertLess(prompt.index(ai.SEARCH_START_MARKER),
                        prompt.index(ai.SEARCH_END_MARKER))

    def test_covers_five_stances_and_no_fabrication_rule(self):
        prompt = self._bundle(target_count=40)["prompt"]
        for token in ("seminal", "recent", "review", "support", "oppose"):
            self.assertIn(token, prompt)
        for needle in ("严禁编造 DOI 或论文", "不确定", "150–300", "cnki_query",
                       "ai_quality_flag", "ai_filter_reason", "ai_reason",
                       "输出格式要求", "最多 50 条", "约 50 条"):
            self.assertIn(needle, prompt)

    def test_target_count_snaps_to_15_30_50(self):
        self.assertIn("约 15 条", self._bundle(target_count=3)["prompt"])
        self.assertIn("约 30 条", self._bundle(target_count=20)["prompt"])
        self.assertIn("约 50 条", self._bundle(target_count=120)["prompt"])

    def test_language_and_quality_tier_hints(self):
        zh = self._bundle(language="zh", quality_tier="strict")["prompt"]
        self.assertIn("以中文文献为主", zh)
        self.assertIn("严格：只保留顶刊", zh)
        en = self._bundle(language="en", quality_tier="loose")["prompt"]
        self.assertIn("以英文文献为主", en)
        self.assertIn("宽松：只排除明显不相关", en)
        both = self._bundle(language="bilingual")["prompt"]
        self.assertIn("中英文文献兼顾", both)

    def test_local_agent_instructions_name_the_three_mcp_tools(self):
        plain = self._bundle()["prompt"]
        self.assertNotIn("litman_get_search_brief", plain)
        local = self._bundle(for_local_agent=True, brief_id="sb-local-9")["prompt"]
        for tool_name in ("litman_get_search_brief", "litman_search_academic",
                          "litman_submit_search_result"):
            self.assertIn(tool_name, local)
        self.assertIn("sb-local-9", local)
        self.assertIn("不碰影子库", local)

    def test_prompt_template_itself_parses_to_empty(self):
        parsed = ai.parse_ai_search_response(self._bundle()["prompt"])
        self.assertEqual(parsed["parse_mode"], "none")
        self.assertEqual(parsed["items"], [])
        self.assertTrue(parsed["warnings"])

    def test_optional_author_and_journal_lines(self):
        prompt = self._bundle(author="张三", journal="中国农业科学",
                              year_from=2018, year_to=2026)["prompt"]
        self.assertIn("作者限定：张三", prompt)
        self.assertIn("期刊限定：中国农业科学", prompt)
        self.assertIn("2018–2026", prompt)


# --------------------------------------------------------------------------- #
# 2. 多级容错解析
# --------------------------------------------------------------------------- #
class ParseTests(unittest.TestCase):
    def test_takes_last_valid_marked_block(self):
        first = _marked({"summary": "first", "items": [{"title": "First Paper"}]})
        second = _marked({"summary": "second", "items": [{"title": "Second Paper"}]})
        parsed = ai.parse_ai_search_response("前言\n" + first + "\n中间\n" + second)
        self.assertEqual(parsed["parse_mode"], "markers")
        self.assertEqual(parsed["summary"], "second")
        self.assertEqual([item["title"] for item in parsed["items"]], ["Second Paper"])

    def test_skips_template_placeholder_block_and_keeps_real_answer(self):
        template = _marked({
            "summary": "<研究主题> 的 150–300 字中文综述",
            "items": [{"title": "<文献标题>", "doi": "<DOI>"}],
        })
        parsed = ai.parse_ai_search_response("输出格式要求：\n" + template + "\n" + ANSWER_TEXT)
        self.assertEqual(parsed["parse_mode"], "markers")
        self.assertEqual(parsed["items"][0]["title"], "Deep learning")

    def test_markdown_fenced_json(self):
        text = ("这是回答：\n```json\n"
                + json.dumps({"summary": "s", "items": [{"title": "Fenced Paper",
                                                         "doi": "10.1000/fence"}]},
                             ensure_ascii=False)
                + "\n```\n")
        parsed = ai.parse_ai_search_response(text)
        self.assertEqual(parsed["parse_mode"], "markdown")
        self.assertEqual(parsed["items"][0]["doi"], "10.1000/fence")
        self.assertTrue(any("Markdown" in warning for warning in parsed["warnings"]))

    def test_bare_json_with_items(self):
        payload = {"summary": "裸 JSON", "items": [{"title": "Bare Paper",
                                                    "doi": "10.1000/bare"}]}
        parsed = ai.parse_ai_search_response("结果如下：" + json.dumps(payload))
        self.assertEqual(parsed["parse_mode"], "json")
        self.assertEqual(parsed["summary"], "裸 JSON")
        self.assertEqual(len(parsed["items"]), 1)

    def test_salvage_truncated_marker_recovers_complete_items(self):
        raw = (ai.SEARCH_START_MARKER + '\n{"summary": "热", "items": ['
               '{"title": "Complete One", "doi": "10.1000/one", "stance": "经典"},'
               ' {"title": "Trunc')
        parsed = ai.parse_ai_search_response(raw)
        self.assertEqual(parsed["parse_mode"], "salvage")
        self.assertEqual(len(parsed["items"]), 1)
        self.assertEqual(parsed["items"][0]["title"], "Complete One")
        self.assertEqual(parsed["items"][0]["stance"], "seminal")
        self.assertEqual(parsed["summary"], "热")
        self.assertTrue(any("恢复" in warning for warning in parsed["warnings"]))

    def test_salvage_falls_back_to_doi_extraction(self):
        raw = ai.SEARCH_START_MARKER + "\nsee 10.1000/aaa111 and 10.1000/bbb222"
        parsed = ai.parse_ai_search_response(raw)
        self.assertEqual(parsed["parse_mode"], "salvage")
        self.assertEqual([item["doi"] for item in parsed["items"]],
                         ["10.1000/aaa111", "10.1000/bbb222"])

    def test_line_items_fallback(self):
        text = ("下面是我找到的文献：\n"
                "- Smith J. Deep learning for crop breeding. Nature, 2020. "
                "doi:10.1000/line1\n"
                "- 张三. 基于深度学习的作物表型分析. 中国农业科学, 2022, 55(3): 1-10.\n")
        parsed = ai.parse_ai_search_response(text)
        self.assertEqual(parsed["parse_mode"], "lines")
        self.assertEqual(len(parsed["items"]), 2)
        self.assertEqual(parsed["items"][0]["doi"], "10.1000/line1")
        self.assertEqual(parsed["items"][0]["year"], 2020)
        self.assertEqual(parsed["items"][1]["year"], 2022)

    def test_garbage_returns_none_mode_with_warning(self):
        parsed = ai.parse_ai_search_response("抱歉，我无法回答这个问题。")
        self.assertEqual(parsed["parse_mode"], "none")
        self.assertEqual(parsed["items"], [])
        self.assertIn("未从响应中解析出候选文献", parsed["warnings"])

    def test_item_normalisation_and_invalid_doi_cleared(self):
        raw = _marked({"summary": "s", "items": [
            {"title": "  Paper   One  ", "doi": "https://doi.org/10.1000/ABC",
             "authors": "张三；李四;Wang", "year": "2021", "journal": "J",
             "stance": "经典", "reason": "r", "ai_quality_flag": "LOW",
             "ai_filter_reason": "水刊"},
            {"title": "", "doi": ""},
            {"title": "Bad DOI", "doi": "10.12/notvalid"},
        ]})
        parsed = ai.parse_ai_search_response(raw)
        self.assertEqual(parsed["parse_mode"], "markers")
        self.assertEqual(len(parsed["items"]), 2)
        first = parsed["items"][0]
        self.assertEqual(first["title"], "Paper One")
        self.assertEqual(first["doi"], "10.1000/abc")
        self.assertEqual(first["authors"], ["张三", "李四", "Wang"])
        self.assertEqual(first["year"], 2021)
        self.assertEqual(first["stance"], "seminal")
        self.assertEqual(first["ai_reason"], "r")
        self.assertEqual(first["ai_quality_flag"], "low")
        self.assertEqual(first["ai_filter_reason"], "水刊")
        self.assertEqual(parsed["items"][1]["doi"], "")
        self.assertTrue(any("DOI 不合法" in w for w in parsed["warnings"]))
        self.assertTrue(any("忽略 1 条" in w for w in parsed["warnings"]))

    def test_items_with_both_title_and_doi_missing_are_dropped(self):
        raw = _marked({"items": [{"title": "", "doi": ""}, {"title": "Kept"}]})
        parsed = ai.parse_ai_search_response(raw)
        self.assertEqual([item["title"] for item in parsed["items"]], ["Kept"])


# --------------------------------------------------------------------------- #
# 3. 预设、自定义站点与配置
# --------------------------------------------------------------------------- #
class PresetAndConfigTests(unittest.TestCase):
    def test_builtin_presets_are_complete(self):
        presets = ai.BUILTIN_WEB_AI_PRESETS
        self.assertEqual(tuple(item["id"] for item in presets),
                         ("deepseek", "kimi", "chatgpt", "claude", "gemini",
                          "perplexity", "metaso"))
        self.assertEqual(tuple(ai.BUILTIN_WEB_AI_IDS), tuple(WEB_AI_BUILTIN_IDS))
        for item in presets:
            self.assertTrue(item["builtin"])
            self.assertTrue(item["url"].startswith("https://"))
            self.assertTrue(item["match_hosts"])
            self.assertIn("div[contenteditable='true'], textarea", item["input_selectors"])
            self.assertIn("button[type='submit']", item["send_selectors"])

    def test_custom_site_validation_rejects_bad_schemes_and_credentials(self):
        good = {"id": "myai", "name": "My AI", "url": "https://my.example.com/chat",
                "input_selectors": ["textarea"], "send_selectors": ["button.send"]}
        entry = ai.normalize_custom_web_ai_site(good)
        self.assertEqual(entry["id"], "myai")
        self.assertFalse(entry["builtin"])
        self.assertEqual(entry["match_hosts"], ["my.example.com", "www.my.example.com"])
        for bad in (
            {"name": "JS", "url": "javascript:alert(1)"},
            {"name": "File", "url": "file:///etc/passwd"},
            {"name": "Data", "url": "data:text/html,<script>alert(1)</script>"},
            {"name": "FTP", "url": "ftp://example.com/"},
            {"name": "NoScheme", "url": "example.com"},
            {"name": "Cred", "url": "https://user:pass@example.com/"},
            {"name": "DeepSeek", "url": "https://deepseek.example.com/"},
            {"id": "Bad ID!", "name": "Bad", "url": "https://example.com/"},
            "not-a-dict",
            None,
        ):
            with self.assertRaises(ValueError):
                ai.normalize_custom_web_ai_site(bad)

    def test_effective_presets_adds_custom_and_skips_bad_entries(self):
        custom = [
            {"id": "myai", "name": "My AI", "url": "https://my.example.com/"},
            {"id": "evil", "name": "Evil", "url": "javascript:alert(1)"},
            {"id": "deepseek", "name": "Dup", "url": "https://dup.example.com/"},
        ]
        presets = ai.effective_web_ai_presets(custom)
        self.assertEqual(len(presets), 8)
        self.assertEqual(presets[-1]["id"], "myai")
        self.assertFalse(presets[-1]["builtin"])
        self.assertNotIn("evil", [item["id"] for item in presets])

    def test_resolve_site_by_id_casefolded_dict_and_unknown(self):
        self.assertEqual(ai.resolve_web_ai_site("DEEPSEEK")["id"], "deepseek")
        self.assertIsNone(ai.resolve_web_ai_site("nope"))
        custom = [{"id": "myai", "name": "My AI", "url": "https://my.example.com/"}]
        self.assertEqual(ai.resolve_web_ai_site("myai", custom)["url"],
                         "https://my.example.com/")
        self.assertEqual(ai.resolve_web_ai_site({"id": "myai", "name": "My AI",
                                                 "url": "https://my.example.com/"},
                                                custom)["id"], "myai")
        self.assertIsNone(ai.resolve_web_ai_site(
            {"name": "Evil", "url": "javascript:alert(1)"}, custom))

    def test_portable_config_roundtrip_normalises_web_ai_fields(self):
        cfg = PortableConfig(
            web_ai_sites=[{"id": "MYAI", "name": "My AI", "url": "https://my.example.com/"}],
            web_ai_default_id="MYAI")
        self.assertEqual(cfg.web_ai_sites[0]["id"], "myai")
        self.assertEqual(cfg.web_ai_default_id, "myai")
        data = cfg.to_dict()
        self.assertEqual(data["web_ai_default_id"], "myai")
        self.assertEqual(data["web_ai_sites"][0]["id"], "myai")
        restored = PortableConfig.from_dict(data)
        self.assertEqual(restored.web_ai_sites[0]["id"], "myai")
        self.assertEqual(restored.web_ai_default_id, "myai")
        empty = PortableConfig(web_ai_default_id="nope")
        self.assertEqual(empty.web_ai_default_id, "")

    def test_from_dict_drops_bad_saved_sites(self):
        cfg = PortableConfig.from_dict({
            "web_ai_sites": [
                {"id": "ok1", "name": "OK", "url": "https://ok.example.com/"},
                {"id": "bad1", "name": "Bad", "url": "javascript:alert(1)"},
            ],
            "web_ai_default_id": "OK1",
        })
        self.assertEqual([item["id"] for item in cfg.web_ai_sites], ["ok1"])
        self.assertEqual(cfg.web_ai_default_id, "ok1")

    def test_normalize_web_ai_sites_enforces_list_and_max(self):
        with self.assertRaises(PortableError):
            normalize_web_ai_sites("not-a-list")
        too_many = [{"id": "s%d" % i, "name": "S", "url": "https://s%d.example.com/" % i}
                    for i in range(21)]
        with self.assertRaises(PortableError):
            normalize_web_ai_sites(too_many)

    def test_brief_and_history_file_protocol(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(ai.read_search_brief(root))
            params = SearchParams(query="deep learning", target_count=30)
            bundle = ai.build_panoramic_prompt(params, brief_id="sb-custom-1")
            brief = ai.write_search_brief(root, params, bundle)
            self.assertEqual(brief["brief_id"], "sb-custom-1")
            self.assertEqual(brief["submitted_session_id"], "")
            self.assertTrue(ai.brief_path(root).is_file())
            self.assertEqual(ai.brief_path(root).parent.name, "staging_discovery")
            self.assertEqual(ai.read_search_brief(root)["brief_id"], "sb-custom-1")
            self.assertEqual(ai.read_search_brief(root, "sb-custom-1")["query"],
                             "deep learning")
            self.assertIsNone(ai.read_search_brief(root, "sb-other"))
            updated = ai.update_search_brief_submission(root, "sb-custom-1", "sess-9")
            self.assertEqual(updated["submitted_session_id"], "sess-9")
            self.assertTrue(updated["submitted_at"])
            again = ai.write_search_brief(root, params, {"cnki_query": "SU='x'"})
            self.assertTrue(again["brief_id"].startswith("sb-"))
            self.assertIsNone(ai.read_search_brief(root, "sb-custom-1"))

            # 历史：去重 + 最新在前 + 最多 20 条
            for index in range(25):
                ai.record_search_history(root, {
                    "session_id": "sess-%d" % index, "mode": "quick",
                    "source": "test", "query": "q%d" % index})
            entries = ai.list_search_history(root)
            self.assertEqual(len(entries), 20)
            self.assertEqual(entries[0]["session_id"], "sess-24")
            self.assertTrue(entries[0]["recorded_at"])
            ai.record_search_history(root, {
                "session_id": "sess-5", "mode": "quick", "source": "test",
                "query": "updated"})
            entries = ai.list_search_history(root)
            self.assertEqual(len(entries), 20)
            self.assertEqual(entries[0]["session_id"], "sess-5")
            self.assertEqual(entries[0]["query"], "updated")
            self.assertEqual(sum(1 for item in entries
                                 if item["session_id"] == "sess-5"), 1)
            self.assertEqual(len(ai.list_search_history(root, 3)), 3)


# --------------------------------------------------------------------------- #
# 4. 网页 AI CDP 桥
# --------------------------------------------------------------------------- #
class CdpBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_focuses_inserts_text_and_clicks_send(self):
        session, ports, factory = _make_cdp()
        result = await cdp.send_prompt_to_web_ai(
            "deepseek", "请检索深度学习的奠基文献", port=9333, cdp_factory=factory)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "sent")
        self.assertEqual(result["send_method"], "button")
        self.assertEqual(result["site_id"], "deepseek")
        self.assertEqual(result["target_id"], "T1")
        self.assertEqual(result["input_selector"], "textarea#chat-input")
        self.assertEqual(ports, [9333])
        self.assertEqual(session.sent, [("Input.insertText",
                                         {"text": "请检索深度学习的奠基文献"})])
        self.assertEqual(session.navigated, [])
        self.assertTrue(any(item["user_gesture"] for item in session.evals))

    async def test_send_falls_back_to_enter_when_button_missing(self):
        session, _ports, factory = _make_cdp(click={"clicked": False, "selector": ""})
        result = await cdp.send_prompt_to_web_ai("deepseek", "hello", cdp_factory=factory)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["send_method"], "enter")
        methods = [method for method, _params in session.sent]
        self.assertEqual(methods, ["Input.insertText", "Input.dispatchKeyEvent",
                                   "Input.dispatchKeyEvent"])
        key_down = session.sent[1][1]
        key_up = session.sent[2][1]
        self.assertEqual(key_down["type"], "keyDown")
        self.assertEqual(key_down["text"], "\r")
        self.assertEqual(key_down["windowsVirtualKeyCode"], 13)
        self.assertEqual(key_up["type"], "keyUp")

    async def test_auto_send_false_only_fills(self):
        session, _ports, factory = _make_cdp()
        result = await cdp.send_prompt_to_web_ai(
            "deepseek", "hello", auto_send=False, cdp_factory=factory)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "filled")
        self.assertEqual(result["send_method"], "")
        self.assertEqual([method for method, _ in session.sent], ["Input.insertText"])
        self.assertFalse(any(item["user_gesture"] for item in session.evals))

    async def test_blank_tab_is_navigated_to_preset_url(self):
        session, _ports, factory = _make_cdp(targets=[_target("T2", "about:blank")])
        result = await cdp.send_prompt_to_web_ai("deepseek", "hello", cdp_factory=factory)
        self.assertTrue(result["ok"], result)
        self.assertEqual(session.navigated, ["https://chat.deepseek.com/"])
        self.assertEqual(result["target_id"], "T2")

    async def test_no_tab_reports_missing_tab(self):
        _session, _ports, factory = _make_cdp(targets=[])
        result = await cdp.send_prompt_to_web_ai("deepseek", "hello", cdp_factory=factory)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "E_CDP_TAB_NOT_FOUND")

    async def test_empty_prompt_and_unknown_site_do_not_touch_cdp(self):
        _session, ports, factory = _make_cdp()
        empty = await cdp.send_prompt_to_web_ai("deepseek", "   ", cdp_factory=factory)
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["error"], "E_PROMPT_EMPTY")
        unknown = await cdp.send_prompt_to_web_ai("nope", "hello", cdp_factory=factory)
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["error"], "E_WEB_AI_SITE_UNKNOWN")
        self.assertEqual(ports, [])

    async def test_port_9222_is_refused_before_connecting(self):
        _session, ports, factory = _make_cdp()
        result = await cdp.send_prompt_to_web_ai("deepseek", "hello", port=9222,
                                                 cdp_factory=factory)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "E_CHROME_PORT_FORBIDDEN")
        self.assertEqual(ports, [])

    async def test_cloudflare_captcha_redline_stops_with_chinese_guidance(self):
        session, _ports, factory = _make_cdp(
            targets=[_target("T3", "https://chatgpt.com/", title="Just a moment...")],
            focus={"found": False, "selector": "", "tag": ""},
            page={"url": "https://chatgpt.com/", "title": "Just a moment...",
                  "text": "Checking your browser before accessing..."})
        result = await cdp.send_prompt_to_web_ai("chatgpt", "hello", cdp_factory=factory)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "captcha_required")
        self.assertEqual(result["action"], "CAPTCHA_REQUIRED")
        self.assertEqual(result["error"], "E_WEB_AI_CAPTCHA")
        self.assertIn("验证码", result["detail"])
        self.assertIn("不会绕过", result["detail"])
        self.assertEqual(session.sent, [])

    async def test_login_wall_redline_returns_need_human(self):
        session, _ports, factory = _make_cdp(
            focus={"found": False, "selector": "", "tag": ""},
            page={"url": "https://chat.deepseek.com/sign_in", "title": "登录",
                  "text": "请先登录后继续"})
        result = await cdp.send_prompt_to_web_ai("deepseek", "hello", cdp_factory=factory)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "need_human")
        self.assertEqual(result["action"], "NEED_HUMAN")
        self.assertEqual(result["error"], "E_WEB_AI_NEED_HUMAN")
        self.assertIn("登录", result["detail"])
        self.assertEqual(session.sent, [])

    async def test_normal_page_without_input_is_not_a_redline(self):
        session, _ports, factory = _make_cdp(
            focus={"found": False, "selector": "", "tag": ""},
            page={"url": "https://chat.deepseek.com/", "title": "DeepSeek",
                  "text": "新对话"})
        result = await cdp.send_prompt_to_web_ai("deepseek", "hello", cdp_factory=factory)
        self.assertFalse(result["ok"])
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["error"], "E_WEB_AI_INPUT_NOT_FOUND")
        self.assertEqual(session.sent, [])

    async def test_capture_reads_marker_answer_via_cdp(self):
        scan = {"url": "https://chat.deepseek.com/", "title": "DeepSeek",
                "text": "回答如下：\n" + ANSWER_TEXT, "pre_texts": [ANSWER_TEXT]}
        session, _ports, factory = _make_cdp(scan=scan)
        result = await cdp.capture_response_from_web_ai(
            target_id="T1", site="deepseek", cdp_factory=factory)
        self.assertEqual(result["status"], "captured")
        self.assertTrue(result["has_end_marker"])
        self.assertEqual(result["raw_text"], ANSWER_TEXT)
        self.assertEqual(result["target_id"], "T1")
        self.assertEqual(len(result["content_hash"]), 64)
        self.assertEqual(result["parse_mode"], "markers")
        self.assertTrue(session.sent == [])

    async def test_capture_refuses_9222_and_reports_missing_tab(self):
        _session, ports, factory = _make_cdp()
        refused = await cdp.capture_response_from_web_ai(port=9222, cdp_factory=factory)
        self.assertEqual(refused["status"], "not_found")
        self.assertEqual(refused["error"], "E_CHROME_PORT_FORBIDDEN")
        self.assertEqual(ports, [])
        _session, _ports, empty_factory = _make_cdp(targets=[])
        missing = await cdp.capture_response_from_web_ai(cdp_factory=empty_factory)
        self.assertEqual(missing["status"], "not_found")
        self.assertEqual(missing["error"], "E_CDP_TAB_NOT_FOUND")

    async def test_open_cnki_search_tab_url_encoded_and_reuses_tab(self):
        query = "SU='deep learning' AND YE=2020-2026"
        session, _ports, factory = _make_cdp(targets=[_target("T1", "about:blank")])
        opened = await cdp.open_cnki_search_tab(query, cdp_factory=factory)
        self.assertTrue(opened["ok"], opened)
        self.assertEqual(opened["status"], "opened")
        self.assertEqual(opened["url"], cdp.CNKI_SEARCH_URL + quote(query, safe=""))
        self.assertFalse(opened["reused_tab"])
        self.assertEqual(session.navigated, [opened["url"]])

        existing = _target("T9", "https://kns.cnki.net/kns8s/defaultresult/index?kw=old")
        session2, _ports2, factory2 = _make_cdp(targets=[existing])
        reused = await cdp.open_cnki_search_tab(query, cdp_factory=factory2)
        self.assertTrue(reused["reused_tab"])
        self.assertEqual(reused["target_id"], "T9")
        self.assertEqual(session2.navigated, [opened["url"]])

        empty = await cdp.open_cnki_search_tab("   ", cdp_factory=factory)
        self.assertFalse(empty["ok"])
        self.assertEqual(empty["error"], "E_QUERY_REQUIRED")

    async def test_open_cnki_refuses_9222(self):
        _session, ports, factory = _make_cdp()
        result = await cdp.open_cnki_search_tab("SU='x'", port=9222, cdp_factory=factory)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "E_CHROME_PORT_FORBIDDEN")
        self.assertEqual(ports, [])


class CaptureScanTests(unittest.TestCase):
    def test_waiting_generating_captured_states(self):
        waiting = cdp.analyze_capture_scan({"url": "https://chat.deepseek.com/",
                                            "title": "DeepSeek", "text": "",
                                            "pre_texts": []})
        self.assertEqual(waiting["status"], "waiting")
        self.assertFalse(waiting["has_end_marker"])

        partial = (ai.SEARCH_START_MARKER
                   + '\n{"summary": "加载中", "items": [{"title": "Partial')
        generating = cdp.analyze_capture_scan({"url": "https://chat.deepseek.com/",
                                               "title": "DeepSeek", "text": partial,
                                               "pre_texts": []})
        self.assertEqual(generating["status"], "generating")
        self.assertFalse(generating["has_end_marker"])
        self.assertIn("Partial", generating["raw_text"])
        self.assertEqual(len(generating["content_hash"]), 64)

        captured = cdp.analyze_capture_scan({"url": "https://chat.deepseek.com/",
                                             "title": "DeepSeek",
                                             "text": "答案：\n" + ANSWER_TEXT,
                                             "pre_texts": []})
        self.assertEqual(captured["status"], "captured")
        self.assertTrue(captured["has_end_marker"])
        self.assertEqual(captured["raw_text"], ANSWER_TEXT)
        self.assertEqual(captured["parse_mode"], "markers")

    def test_pre_texts_are_scanned_when_body_has_no_markers(self):
        captured = cdp.analyze_capture_scan({"url": "https://chat.deepseek.com/",
                                             "title": "DeepSeek",
                                             "text": "只是普通页面文字",
                                             "pre_texts": ["无关", ANSWER_TEXT]})
        self.assertEqual(captured["status"], "captured")
        self.assertEqual(captured["raw_text"], ANSWER_TEXT)

    def test_template_block_is_skipped_for_real_answer(self):
        prompt = ai.build_panoramic_prompt(SearchParams(query="x"))["prompt"]
        captured = cdp.analyze_capture_scan({"url": "https://chat.deepseek.com/",
                                             "title": "DeepSeek",
                                             "text": prompt + "\n" + ANSWER_TEXT,
                                             "pre_texts": []})
        self.assertEqual(captured["status"], "captured")
        self.assertEqual(captured["raw_text"], ANSWER_TEXT)

    def test_captcha_and_login_redlines(self):
        captcha = cdp.analyze_capture_scan({
            "url": "https://chatgpt.com/", "title": "Just a moment...",
            "text": "Verify you are human", "pre_texts": []})
        self.assertEqual(captcha["status"], "captcha_required")
        self.assertEqual(captcha["action"], "CAPTCHA_REQUIRED")
        self.assertEqual(captcha["error"], "E_WEB_AI_CAPTCHA")
        login = cdp.analyze_capture_scan({
            "url": "https://claude.ai/login", "title": "Claude",
            "text": "请先登录", "pre_texts": []})
        self.assertEqual(login["status"], "need_human")
        self.assertEqual(login["action"], "NEED_HUMAN")
        self.assertEqual(login["error"], "E_WEB_AI_NEED_HUMAN")

    def test_detect_block_signal_direct(self):
        self.assertIsNone(cdp.detect_web_ai_block_signal(
            "https://chat.deepseek.com/", "DeepSeek", "你好"))
        self.assertEqual(cdp.detect_web_ai_block_signal(
            "https://x.example/", "安全验证", "")["status"], "captcha_required")
        self.assertEqual(cdp.detect_web_ai_block_signal(
            "https://x.example/login", "", "")["status"], "need_human")


# --------------------------------------------------------------------------- #
# 5. 后台轮询状态机
# --------------------------------------------------------------------------- #
class _FakeClock:
    def __init__(self, start=1000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += float(seconds)


class _DummyStore:
    pass


def _captured(text=ANSWER_TEXT, url="https://chat.deepseek.com/"):
    return {"status": "captured", "raw_text": text, "has_end_marker": True, "url": url}


class WatchManagerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.params = SearchParams(query="deep learning")
        bundle = ai.build_panoramic_prompt(self.params)
        self.brief = ai.write_search_brief(self.root, self.params, bundle)

    async def asyncTearDown(self):
        self._tmp.cleanup()

    def _build(self, sequence, *, verify_fn=None, verify_error=False, **kwargs):
        calls = {"capture": 0, "verify": []}

        async def capture(**_kw):
            calls["capture"] += 1
            item = sequence[min(calls["capture"] - 1, len(sequence) - 1)]
            return dict(item)

        def verify(parsed, params, *, store=None, settings=None, http_get=None,
                   http_get_json=None, **_kw):
            calls["verify"].append({"parsed": parsed, "params": params, "store": store})
            if verify_error:
                raise RuntimeError("verify boom")
            return {"session_id": "sess-watch-1", "summary": parsed.get("summary"),
                    "cnki_query": parsed.get("cnki_query"),
                    "stats": {"items": len(parsed.get("items") or [])}}

        clock = _FakeClock()
        manager = WebAiWatchManager(
            self.root, site="deepseek", params=self.params, store=_DummyStore(),
            capture_fn=capture, verify_fn=verify_fn or verify, sleep_fn=clock.sleep,
            clock_fn=clock, poll_seconds=2.0, stable_gap_seconds=1.5,
            max_wait_seconds=kwargs.pop("max_wait_seconds", 300.0), **kwargs)
        return manager, calls, clock

    async def test_stable_hash_imports_and_writes_back_brief(self):
        manager, calls, _clock = self._build([_captured(), _captured()])
        snap = manager.start(site="deepseek", params=self.params,
                             brief_id=self.brief["brief_id"])
        self.assertEqual(snap["status"], "waiting")
        self.assertTrue(snap["running"])
        final = await manager.wait(timeout=5.0)
        self.assertEqual(final["status"], "imported")
        self.assertEqual(final["session_id"], "sess-watch-1")
        self.assertEqual(final["parse_mode"], "markers")
        self.assertFalse(final["running"])
        self.assertTrue(final["has_end_marker"])
        self.assertEqual(len(final["content_hash"]), 64)
        self.assertEqual(final["result"]["session_id"], "sess-watch-1")
        self.assertEqual(final["result"]["stats"], {"items": 1})
        self.assertEqual(final["result"]["summary"], ANSWER_OBJ["summary"])
        self.assertEqual(calls["capture"], 2)
        self.assertEqual(len(calls["verify"]), 1)
        verified = calls["verify"][0]
        self.assertEqual(verified["parsed"]["items"][0]["title"], "Deep learning")
        self.assertEqual(verified["parsed"]["items"][0]["stance"], "seminal")
        self.assertEqual(verified["params"].query, "deep learning")
        stored = ai.read_search_brief(self.root, self.brief["brief_id"])
        self.assertEqual(stored["submitted_session_id"], "sess-watch-1")
        self.assertTrue(stored["submitted_at"])

    async def test_hash_must_stabilise_across_two_polls(self):
        first = _captured(text=_marked({
            "summary": "旧", "items": [{"title": "Old Answer"}]}))
        second = _captured(text=_marked({
            "summary": "新", "items": [{"title": "Second Answer"}]}))
        manager, calls, _clock = self._build([first, second, second])
        manager.start(site="deepseek", params=self.params)
        final = await manager.wait(timeout=5.0)
        self.assertEqual(final["status"], "imported")
        self.assertEqual(calls["capture"], 3)
        self.assertEqual(calls["verify"][0]["parsed"]["items"][0]["title"],
                         "Second Answer")

    async def test_captcha_required_stops_watching(self):
        manager, calls, _clock = self._build([{
            "status": "captcha_required", "detail": "请手动完成验证",
            "action": "CAPTCHA_REQUIRED", "error": "E_WEB_AI_CAPTCHA"}])
        manager.start(site="deepseek", params=self.params)
        final = await manager.wait(timeout=5.0)
        self.assertEqual(final["status"], "captcha_required")
        self.assertEqual(final["error"], "E_WEB_AI_CAPTCHA")
        self.assertIn("手动完成验证", final["detail"])
        self.assertFalse(final["running"])
        self.assertEqual(calls["capture"], 1)
        self.assertEqual(calls["verify"], [])

    async def test_need_human_stops_watching(self):
        manager, calls, _clock = self._build([{
            "status": "need_human", "detail": "请先登录"}])
        manager.start(site="deepseek", params=self.params)
        final = await manager.wait(timeout=5.0)
        self.assertEqual(final["status"], "need_human")
        self.assertEqual(final["error"], "E_WEB_AI_NEED_HUMAN")
        self.assertFalse(final["running"])
        self.assertEqual(calls["verify"], [])

    async def test_timeout_sets_error(self):
        manager, calls, _clock = self._build([{"status": "waiting"}],
                                             max_wait_seconds=1.0)
        manager.start(site="deepseek", params=self.params)
        final = await manager.wait(timeout=5.0)
        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"], "E_WEB_AI_TIMEOUT")
        self.assertFalse(final["running"])
        self.assertEqual(calls["capture"], 1)

    async def test_fatal_capture_error_stops(self):
        manager, _calls, _clock = self._build([{
            "status": "not_found", "error": "E_CDP_UNREACHABLE",
            "detail": "Chrome :9333 不可达"}])
        manager.start(site="deepseek", params=self.params)
        final = await manager.wait(timeout=5.0)
        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"], "E_CDP_UNREACHABLE")

    async def test_unparseable_answer_sets_parse_error(self):
        garbage = (ai.SEARCH_START_MARKER + "\n这里没有任何可解析的 JSON 或 DOI\n"
                   + ai.SEARCH_END_MARKER)
        manager, calls, _clock = self._build([_captured(garbage), _captured(garbage)])
        manager.start(site="deepseek", params=self.params)
        final = await manager.wait(timeout=5.0)
        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"], "E_WEB_AI_PARSE")
        self.assertEqual(calls["verify"], [])

    async def test_verify_failure_sets_verify_error(self):
        manager, calls, _clock = self._build([_captured(), _captured()],
                                             verify_error=True)
        manager.start(site="deepseek", params=self.params)
        final = await manager.wait(timeout=5.0)
        self.assertEqual(final["status"], "error")
        self.assertEqual(final["error"], "E_WEB_AI_VERIFY")
        self.assertIn("verify boom", final["detail"])
        self.assertEqual(len(calls["verify"]), 1)

    async def test_cancel_resets_to_idle(self):
        async def forever(_seconds):
            await asyncio.Event().wait()

        manager = WebAiWatchManager(
            self.root, site="deepseek", params=self.params, store=_DummyStore(),
            verify_fn=lambda *a, **k: {"session_id": "never"},
            capture_fn=lambda **kw: _async_value({"status": "waiting"}),
            sleep_fn=forever, clock_fn=_FakeClock(), poll_seconds=5.0)
        manager.start(site="deepseek", params=self.params)
        await asyncio.sleep(0)
        result = await manager.cancel()
        self.assertEqual(result["status"], "idle")
        self.assertFalse(result["running"])
        self.assertEqual(result["session_id"], "")

    async def test_brief_params_used_when_manager_has_none(self):
        manager, calls, _clock = self._build([_captured(), _captured()])
        manager.params = None
        manager.start(site="deepseek")
        final = await manager.wait(timeout=5.0)
        self.assertEqual(final["status"], "imported")
        self.assertEqual(calls["verify"][0]["params"].query, "deep learning")


async def _async_value(value):
    return value


class WatchManagerSyncTests(unittest.TestCase):
    def test_start_without_running_loop_reports_error(self):
        manager = WebAiWatchManager(None, store=_DummyStore(),
                                    params=SearchParams(query="x"))
        snap = manager.start(site="deepseek")
        self.assertEqual(snap["status"], "error")
        self.assertEqual(snap["error"], "E_NO_EVENT_LOOP")


# --------------------------------------------------------------------------- #
# 6. MCP 3 工具 + 技能契约 + 红线守卫
# --------------------------------------------------------------------------- #
class McpSearchLoopTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_brief(self, *, query="deep learning", target_count=15):
        params = SearchParams(query=query, target_count=target_count)
        bundle = ai.build_panoramic_prompt(params)
        return params, ai.write_search_brief(self.root, params, bundle)

    def test_three_new_tools_metadata_and_forbidden_hints(self):
        names = [tool.name for tool in mcp_tools.TOOLS]
        self.assertEqual(len(names), 17)
        for name, readonly in (("litman_get_search_brief", True),
                               ("litman_search_academic", True),
                               ("litman_submit_search_result", False)):
            self.assertIn(name, names)
            tool = mcp_tools.TOOL_MAP[name]
            self.assertEqual(tool.readonly, readonly)
            self.assertTrue(tool.description.strip())
            self.assertEqual(tool.input_schema["type"], "object")
            self.assertFalse(tool.describe()["annotations"]["destructiveHint"])
        joined = " ".join(names).casefold()
        for hint in mcp_tools.FORBIDDEN_TOOL_HINTS:
            self.assertNotIn(hint, joined)

    def test_get_search_brief_missing_raises_stable_code(self):
        ctx = mcp_tools.ToolContext(self.root)
        with self.assertRaises(mcp_tools.ToolError) as raised:
            mcp_tools.get_search_brief(ctx, {})
        self.assertEqual(raised.exception.code, "E_BRIEF_MISSING")
        with self.assertRaises(mcp_tools.ToolError) as raised:
            mcp_tools.get_search_brief(ctx, {"brief_id": "sb-none"})
        self.assertEqual(raised.exception.code, "E_BRIEF_MISSING")

    def test_brief_submit_offline_roundtrip_and_writeback(self):
        _params, brief = self._write_brief()
        ctx = mcp_tools.ToolContext(self.root)
        got = mcp_tools.get_search_brief(ctx, {"brief_id": brief["brief_id"]})
        self.assertTrue(got["found"])
        self.assertEqual(got["brief_id"], brief["brief_id"])
        self.assertFalse(got["submitted"])
        self.assertIn(ai.SEARCH_START_MARKER, got["brief"]["prompt"])

        result = mcp_tools.submit_search_result(ctx, {
            "brief_id": brief["brief_id"],
            "summary": "领域综述摘要",
            "cnki_query": "SU='deep learning'",
            "items": [
                {"title": "Deep learning", "doi": "10.1038/nature14539",
                 "authors": ["Yann LeCun"], "year": 2015, "journal": "Nature",
                 "stance": "seminal", "ai_reason": "奠基"},
                {"title": "Only a title without DOI", "year": 2024,
                 "stance": "recent"},
            ],
            "offline": True,
        })
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["submitted"])
        self.assertTrue(result["session_id"])
        self.assertEqual(result["brief_id"], brief["brief_id"])
        self.assertFalse(result["wrote_library"])
        self.assertEqual(result["stats"]["items"], 2)
        self.assertEqual(result["stats"]["verified"], 0)
        self.assertEqual(result["stats"]["unverified"], 2)
        self.assertEqual(result["summary"], "领域综述摘要")

        store = DiscoverySessionStore(self.root)
        rows = store.query_rows(result["session_id"])
        self.assertEqual(rows["total"], 2)
        self.assertIsNotNone(store.get_session(result["session_id"]))

        saved = ai.read_search_brief(self.root, brief["brief_id"])
        self.assertEqual(saved["submitted_session_id"], result["session_id"])
        again = mcp_tools.get_search_brief(ctx, {"brief_id": brief["brief_id"]})
        self.assertTrue(again["submitted"])
        self.assertEqual(again["submitted_session_id"], result["session_id"])
        # 全程不碰 Zotero / prefs.js
        self.assertFalse((self.root / "zotero.sqlite").exists())
        self.assertFalse((self.root / "prefs.js").exists())

    def test_submit_validation_errors(self):
        _params, brief = self._write_brief()
        ctx = mcp_tools.ToolContext(self.root)
        with self.assertRaises(mcp_tools.ToolError) as raised:
            mcp_tools.submit_search_result(ctx, {"brief_id": brief["brief_id"],
                                                 "items": []})
        self.assertEqual(raised.exception.code, "E_ITEMS_REQUIRED")
        with self.assertRaises(mcp_tools.ToolError) as raised:
            mcp_tools.submit_search_result(ctx, {"brief_id": "sb-wrong",
                                                 "items": [{"title": "T"}]})
        self.assertEqual(raised.exception.code, "E_BRIEF_MISSING")
        with self.assertRaises(mcp_tools.ToolError) as raised:
            mcp_tools.submit_search_result(ctx, {
                "brief_id": brief["brief_id"], "items": [{"title": "T"}],
                "quality_tier": "extreme", "offline": True})
        self.assertEqual(raised.exception.code, "E_PARAM")

    def test_submit_quality_tier_override_and_query_fallback(self):
        _params, brief = self._write_brief()
        ctx = mcp_tools.ToolContext(self.root)
        out = mcp_tools.submit_search_result(ctx, {
            "brief_id": brief["brief_id"], "items": [{"title": "Paper", "doi": "10.1000/x"}],
            "quality_tier": "strict", "offline": True})
        self.assertTrue(out["ok"])
        rows = DiscoverySessionStore(self.root).query_rows(out["session_id"])
        self.assertEqual(rows["total"], 1)

    def test_search_academic_offline_touches_no_network_and_l1_only(self):
        ctx = mcp_tools.ToolContext(self.root)
        result = mcp_tools.search_academic(ctx, {
            "query": "deep learning", "offline": True, "target_count": 5,
            "sources": ["scihub", "openalex"]})
        self.assertTrue(result["ok"])
        self.assertTrue(result["offline"])
        self.assertEqual(result["count"], 0)
        self.assertNotIn("scihub", result["sources"])
        self.assertEqual(sorted(result["sources"]), ["openalex"])
        self.assertTrue(all(item["status"] != "ok" for item in result["sources"].values()))
        self.assertEqual(result["stats"]["raw"], 0)

        # 只给非法源名时回退到全部五源 L1（永远不含影子库）
        only_bad = mcp_tools.search_academic(ctx, {
            "query": "deep learning", "offline": True, "sources": ["scihub"]})
        self.assertEqual(sorted(only_bad["sources"]),
                         ["crossref", "europepmc", "openalex", "pubscholar",
                          "semantic_scholar"])
        self.assertNotIn("scihub", only_bad["sources"])

    def test_search_academic_parses_injected_openalex_payload(self):
        calls = []

        def fake_json(url, headers=None, timeout=None):
            calls.append(url)
            if "api.openalex.org/works" in url:
                return 200, {"results": [{
                    "id": "https://openalex.org/W1",
                    "doi": "https://doi.org/10.1000/abc",
                    "title": "Deep learning for clinical diagnosis",
                    "display_name": "Deep learning for clinical diagnosis",
                    "publication_year": 2021, "type": "article",
                    "language": "en", "cited_by_count": 120, "fwci": 3.2,
                    "is_retracted": False,
                    "authorships": [{"author": {"display_name": "Alice Zhang"}}],
                    "primary_location": {"source": {
                        "id": "https://openalex.org/S1",
                        "display_name": "Journal of Medical AI"}},
                    "biblio": {"volume": "12", "issue": "3",
                               "first_page": "100", "last_page": "110"},
                }]}, ""
            return 404, None, "HTTPError"

        ctx = mcp_tools.ToolContext(self.root, http_get_json=fake_json)
        result = mcp_tools.search_academic(ctx, {
            "query": "Deep learning clinical diagnosis", "target_count": 5,
            "sources": ["openalex"], "quality_tier": "loose"})
        self.assertTrue(result["ok"], result)
        self.assertGreaterEqual(result["count"], 1)
        first = result["items"][0]
        self.assertEqual(first["doi"], "10.1000/abc")
        self.assertIn("Deep learning", first["title"])
        self.assertEqual(first["sources"], ["openalex"])
        self.assertEqual(result["sources"]["openalex"]["status"], "ok")
        self.assertTrue(any("api.openalex.org/works" in url for url in calls))
        self.assertTrue(result["cnki_query"])

    def test_search_academic_rejects_bad_params(self):
        ctx = mcp_tools.ToolContext(self.root)
        with self.assertRaises(mcp_tools.ToolError) as raised:
            mcp_tools.search_academic(ctx, {"query": "  "})
        self.assertEqual(raised.exception.code, "E_QUERY_REQUIRED")
        with self.assertRaises(mcp_tools.ToolError) as raised:
            mcp_tools.search_academic(ctx, {"query": "x", "year_from": 2025,
                                            "year_to": 2020})
        self.assertEqual(raised.exception.code, "E_PARAM")
        with self.assertRaises(mcp_tools.ToolError) as raised:
            mcp_tools.search_academic(ctx, {"query": "x", "year_from": 99})
        self.assertEqual(raised.exception.code, "E_PARAM")


class SkillContractTests(unittest.TestCase):
    def setUp(self):
        self.text = SKILL.read_text(encoding="utf-8")

    def test_frontmatter_is_complete(self):
        self.assertTrue(self.text.startswith("---\n"))
        header = self.text.split("---", 2)[1]
        meta = parse_skill_frontmatter(self.text)
        self.assertEqual(meta.get("name"), "literature-search")
        self.assertIn("license: internal", header)
        self.assertIn("targets: [codebuddy, codex, claude]", header)
        self.assertIn("version:", header)
        description = meta.get("description") or ""
        self.assertGreater(len(description), 80)
        for tool_name in ("litman_get_search_brief", "litman_search_academic",
                          "litman_submit_search_result"):
            self.assertIn(tool_name, description)
            self.assertIn(tool_name, self.text)

    def test_runtime_contract_and_markers(self):
        for needle in ("Runtime contract (read this first)", "LITMAN_PORTABLE_ROOT",
                       "LITMAN_CLI", "LITMAN_DISCOVERY_DIR", "search_brief.json",
                       "<<<LITMAN_SEARCH_V1>>>", "<<<END_LITMAN_SEARCH_V1>>>",
                       "MCP first"):
            self.assertIn(needle, self.text)
        self.assertLess(self.text.index("litman_get_search_brief"),
                        self.text.index("没有 MCP"))

    def test_safety_rules_are_stated(self):
        for needle in ("严禁编造 DOI", "验证码", "不绕过", "影子库", "Zotero",
                       "不写 Zotero", "L1 合法", "seminal", "review", "support",
                       "oppose", "recent", "E_BRIEF_MISSING"):
            self.assertIn(needle, self.text)

    def test_no_hardcoded_machine_paths(self):
        for pattern in LEAK_PATTERNS:
            self.assertNotIn(pattern, self.text)
        self.assertNotIn("C:\\", self.text)
        self.assertNotIn("/home/", self.text)

    def test_skill_sync_discovers_it(self):
        entries = {entry["name"]: entry for entry in list_bundled_skills(REPO)}
        self.assertIn("literature-search", entries)
        self.assertTrue(entries["literature-search"]["description"].strip())
        self.assertEqual(Path(entries["literature-search"]["skill_md"]).resolve(),
                         SKILL.resolve())
        for name in ("campus-literature-download", "literature-discovery",
                     "reference-adjudication"):
            self.assertIn(name, entries)


class RedlineAndSizeTests(unittest.TestCase):
    def test_new_modules_stay_within_line_limits(self):
        def lines(path):
            return len(path.read_text(encoding="utf-8").splitlines())

        self.assertLessEqual(lines(SEARCH_AI), 450, "search_ai.py 超出 450 行")
        self.assertLessEqual(lines(SEARCH_WEB_CDP), 450, "search_web_cdp.py 超出 450 行")
        self.assertLessEqual(lines(SEARCH_API), 400, "search_api.py 超出 400 行")

    def test_new_modules_contain_no_personal_paths_or_zotero_writes(self):
        targets = [SEARCH_AI, SEARCH_AI_PARSE, SEARCH_WEB_CDP, SEARCH_WEB_WATCH,
                   SEARCH_API, SEARCH_API_HELPERS, SKILL,
                   DISCOVERY_DIR / "search_engine.py", DISCOVERY_DIR / "search_sources.py",
                   DISCOVERY_DIR / "search_quality.py", DISCOVERY_DIR / "search_http.py",
                   DISCOVERY_DIR / "search_verify.py", DISCOVERY_DIR / "search_parsers.py"]
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for pattern in LEAK_PATTERNS:
                self.assertNotIn(pattern, text, "%s 含本机路径" % path.name)
        # 代码模块不得出现 Zotero 数据文件写入；技能只声明"不写 Zotero"。
        for path in (SEARCH_AI, SEARCH_AI_PARSE, SEARCH_WEB_CDP, SEARCH_WEB_WATCH,
                     SEARCH_API, SEARCH_API_HELPERS):
            lowered = path.read_text(encoding="utf-8").lower()
            self.assertNotIn("zotero.sqlite", lowered, path.name)
            self.assertNotIn("prefs.js", lowered, path.name)
        self.assertIn("不写 Zotero", SKILL.read_text(encoding="utf-8"))

    def test_search_modules_never_reference_shadow_library_fetching(self):
        for path in (SEARCH_AI, SEARCH_AI_PARSE, SEARCH_WEB_CDP, SEARCH_WEB_WATCH,
                     SEARCH_API, SEARCH_API_HELPERS):
            lowered = path.read_text(encoding="utf-8").casefold()
            self.assertNotIn("scihub", lowered, path.name)
            self.assertNotIn("_vendor", lowered, path.name)
            self.assertNotIn("enable_shadow_library_fallback", lowered, path.name)

    def test_search_academic_sources_are_l1_only(self):
        from litman.discovery import search_sources

        self.assertEqual(tuple(search_sources.SOURCE_NAMES),
                         ("openalex", "semantic_scholar", "crossref", "europepmc",
                          "pubscholar"))
        for name in search_sources.SOURCE_NAMES:
            self.assertNotIn(name, ("scihub", "libgen", "annas_archive"))


# --------------------------------------------------------------------------- #
# 7. HTTP API（aiohttp 真服务器，全离线）
# --------------------------------------------------------------------------- #
def _fake_quick(params, *, store, settings=None, progress_cb=None, http_get=None,
                http_get_json=None, now_year=None):
    if progress_cb is not None:
        progress_cb({"phase": "source", "title": "OpenAlex", "done": 1, "total": 5})
    return {
        "ok": True, "session_id": "sess-quick-1",
        "session": {"session_id": "sess-quick-1", "status": "completed",
                    "counts": {"total": 1}},
        "search_meta": {"summary": "", "cnki_query": params.query,
                        "stats": {"returned": 1}},
        "sources": {"openalex": {"source": "openalex", "status": "ok", "count": 1}},
        "stats": {"raw": 1, "merged": 1, "returned": 1},
        "cnki_query": params.query,
    }


def _fake_verify(parsed, params, *, store, settings=None, progress_cb=None,
                 http_get=None, http_get_json=None, now_year=None):
    items = parsed.get("items") or []
    return {
        "ok": True, "session_id": "sess-ai-1",
        "session": {"session_id": "sess-ai-1", "status": "completed"},
        "search_meta": {"query": params.query},
        "summary": parsed.get("summary") or "",
        "cnki_query": parsed.get("cnki_query") or params.query,
        "stats": {"items": len(items), "verified": 0, "unverified": len(items)},
    }


class SearchApiHttpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "portable"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>",
                                            encoding="utf-8")
        self.cdp_state = {"targets": [_target()],
                          "session": FakeTabSession()}
        self.factory_ports: list = []

        def factory(port):
            self.factory_ports.append(port)
            return FakeCdpClient(self.cdp_state["targets"], self.cdp_state["session"])

        self.cnki_factory = factory
        self.manager = PipelineManager(self.root)
        from litman.server.app import start_server

        self.handle = await start_server(
            self.root, self.web, pipeline_manager=self.manager,
            cnki_cdp_factory=self.cnki_factory)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self.manager.shutdown(timeout=5.0)
        self._tmp.cleanup()

    def headers(self) -> dict:
        return {TOKEN_HEADER: self.token}

    def reset_cdp(self, targets=None, **kwargs) -> FakeTabSession:
        if targets is not None:
            self.cdp_state["targets"] = list(targets)
        session = FakeTabSession(**kwargs)
        self.cdp_state["session"] = session
        return session

    async def get(self, path: str):
        async with self.session.get(self.base + path, headers=self.headers()) as response:
            return response.status, await response.json()

    async def post(self, path: str, payload=None):
        async with self.session.post(self.base + path, json=payload or {},
                                     headers=self.headers()) as response:
            return response.status, await response.json()

    async def put(self, path: str, payload=None):
        async with self.session.put(self.base + path, json=payload or {},
                                    headers=self.headers()) as response:
            return response.status, await response.json()

    async def _create_brief(self, query="deep learning", **extra):
        params = {"query": query}
        params.update(extra)
        status, body = await self.post("/api/discover/search/prompt",
                                       {"params": params})
        self.assertEqual(status, 200, body)
        return body["brief_id"]

    # -- presets -------------------------------------------------------------
    async def test_presets_get_put_custom_site_and_reject_bad_scheme(self):
        status, body = await self.get("/api/discover/search/web-ai/presets")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["presets"]), 7)
        self.assertEqual([item["id"] for item in body["presets"]],
                         list(WEB_AI_BUILTIN_IDS))
        self.assertEqual(body["default_id"], "")
        self.assertEqual(body["custom"], [])
        self.assertEqual(body["builtin_ids"], list(WEB_AI_BUILTIN_IDS))

        status, body = await self.put("/api/discover/search/web-ai/presets", {
            "sites": [{"id": "myai", "name": "My AI",
                       "url": "https://my.example.com/chat",
                       "input_selectors": ["textarea"],
                       "send_selectors": ["button.send"]}],
            "default_id": "MYAI",
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body["default_id"], "myai")
        self.assertEqual([item["id"] for item in body["custom"]], ["myai"])
        self.assertEqual(len(body["presets"]), 8)
        saved = load_config(init_portable_root(self.root))
        self.assertEqual(saved.web_ai_sites[0]["id"], "myai")
        self.assertEqual(saved.web_ai_default_id, "myai")
        status, again = await self.get("/api/discover/search/web-ai/presets")
        self.assertEqual(status, 200)
        self.assertEqual(again["default_id"], "myai")
        self.assertEqual([item["id"] for item in again["custom"]], ["myai"])

        status, body = await self.put("/api/discover/search/web-ai/presets", {
            "sites": [{"name": "Bad", "url": "javascript:alert(1)"}]})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_CONFIG_WEB_AI_SITE")
        status, body = await self.put("/api/discover/search/web-ai/presets", {
            "sites": [], "default_id": "does-not-exist"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_CONFIG_WEB_AI_SITE")

    # -- prompt / brief ------------------------------------------------------
    async def test_prompt_creates_brief_and_status_reports_submission(self):
        status, body = await self.post("/api/discover/search/prompt", {})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_QUERY_REQUIRED")

        status, body = await self.post("/api/discover/search/prompt", {
            "params": {"query": "deep learning", "target_count": 30,
                       "language": "en", "quality_tier": "strict",
                       "year_from": 2018}})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["brief_id"].startswith("sb-"))
        self.assertIn(ai.SEARCH_START_MARKER, body["prompt"])
        self.assertIn("deep learning", body["prompt"])
        self.assertTrue(body["cnki_query"])
        self.assertTrue(ai.brief_path(self.root).is_file())
        brief_id = body["brief_id"]

        status, status_body = await self.get(
            "/api/discover/search/brief/status?brief_id=" + quote(brief_id))
        self.assertEqual(status, 200, status_body)
        self.assertFalse(status_body["submitted"])
        self.assertEqual(status_body["submitted_session_id"], "")
        self.assertEqual(status_body["brief"]["query"], "deep learning")

        status, missing = await self.get(
            "/api/discover/search/brief/status?brief_id=sb-wrong")
        self.assertEqual(status, 404, missing)
        self.assertEqual(missing["error"], "E_BRIEF_MISSING")

    # -- quick search --------------------------------------------------------
    async def test_quick_search_sync_async_and_history(self):
        with mock.patch("litman.server.search_api.run_quick_search", _fake_quick):
            status, body = await self.post("/api/discover/search/quick", {
                "query": "crispr", "target_count": 15})
            self.assertEqual(status, 200, body)
            self.assertTrue(body["ok"])
            self.assertEqual(body["session_id"], "sess-quick-1")
            self.assertEqual(body["history"]["source"], "quick_api")
            self.assertEqual(body["history"]["query"], "crispr")

            status, history = await self.get("/api/discover/search/history?limit=5")
            self.assertEqual(status, 200, history)
            self.assertTrue(history["ok"])
            self.assertGreaterEqual(history["count"], 1)
            self.assertEqual(history["history"][0]["session_id"], "sess-quick-1")
            stored = ai.list_search_history(self.root)
            self.assertEqual(stored[0]["session_id"], "sess-quick-1")

            status, accepted = await self.post("/api/discover/search/quick", {
                "query": "crispr", "async": True})
            self.assertEqual(status, 202, accepted)
            self.assertTrue(accepted["async"])
            task_id = accepted["task_id"]
            deadline = time.monotonic() + 10.0
            polled = {}
            while time.monotonic() < deadline:
                status, polled = await self.get(
                    "/api/discover/search/quick/" + task_id)
                self.assertEqual(status, 200, polled)
                if polled.get("task", {}).get("state") in ("done", "error"):
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(polled["task"]["state"], "done", polled)
            self.assertEqual(polled["session_id"], "sess-quick-1")
            self.assertTrue(polled["ok"])

        status, body = await self.post("/api/discover/search/quick", {})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_QUERY_REQUIRED")
        status, body = await self.get("/api/discover/search/quick/no-such-task")
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_TASK_MISSING")

    # -- import-ai -----------------------------------------------------------
    async def test_import_ai_parses_markers_writes_back_brief_and_history(self):
        brief_id = await self._create_brief("deep learning")
        raw = "前言\n" + ANSWER_TEXT + "\n后记"
        with mock.patch("litman.server.search_api_helpers.verify_ai_search_result",
                        _fake_verify):
            status, body = await self.post("/api/discover/search/import-ai", {
                "brief_id": brief_id, "raw_text": raw})
            self.assertEqual(status, 200, body)
            self.assertTrue(body["ok"])
            self.assertEqual(body["session_id"], "sess-ai-1")
            self.assertEqual(body["parse_mode"], "markers")
            self.assertEqual(body["brief_id"], brief_id)
            self.assertEqual(body["stats"]["items"], 1)
            self.assertEqual(body["history"]["source"], "ai_import")
            self.assertEqual(body["history"]["parse_mode"], "markers")

            status, brief = await self.get(
                "/api/discover/search/brief/status?brief_id=" + quote(brief_id))
            self.assertEqual(status, 200, brief)
            self.assertTrue(brief["submitted"])
            self.assertEqual(brief["submitted_session_id"], "sess-ai-1")

            status, history = await self.get("/api/discover/search/history")
            self.assertEqual(status, 200, history)
            self.assertEqual(history["history"][0]["session_id"], "sess-ai-1")
            self.assertEqual(history["history"][0]["source"], "ai_import")

            status, structured = await self.post("/api/discover/search/import-ai", {
                "params": {"query": "structured query"},
                "parsed": {"summary": "结构化摘要",
                           "items": [{"title": "Structured Paper",
                                      "doi": "10.1000/struct"}]}})
            self.assertEqual(status, 200, structured)
            self.assertEqual(structured["parse_mode"], "submitted")
            self.assertEqual(structured["stats"]["items"], 1)

        status, body = await self.post("/api/discover/search/import-ai", {
            "params": {"query": "x"}})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_PARSE_INPUT_REQUIRED")
        status, body = await self.post("/api/discover/search/import-ai", {
            "params": {"query": "x"}, "raw_text": "没有任何可解析内容"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_PARSE_EMPTY")

    # -- session rows forwarding --------------------------------------------
    async def test_session_rows_forwards_stance_and_quality_filter(self):
        store = DiscoverySessionStore(self.root)
        session_id = store.create_session(
            [], input_kind="search", source_name="测试检索", resumable=False,
            options={"search_meta": {"mode": "ai"}})
        store.append_file_records(session_id, [
            {"title": "Seminal Paper One", "doi": "10.1000/seminal", "year": 2015},
            {"title": "Filtered Recent Paper", "doi": "10.1000/filtered", "year": 2024},
        ], search_infos=[
            {"stance": "seminal", "quality_filtered": False, "quality_score": 80},
            {"stance": "recent", "quality_filtered": True,
             "quality_filter_reason": "低质", "quality_score": 10},
        ], display_name="测试检索")
        store.finalize_session(session_id)

        base_path = "/api/discover/sessions/%s/rows" % session_id
        status, body = await self.get(
            base_path + "?stance=seminal&quality_filter=passed")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["rows"][0]["title"], "Seminal Paper One")

        status, body = await self.get(base_path + "?quality_filter=filtered")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["total"], 1)
        self.assertEqual(body["rows"][0]["title"], "Filtered Recent Paper")

        status, body = await self.get(base_path + "?stance=recent")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["total"], 1)

        status, body = await self.get(base_path)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["total"], 2)

    # -- web AI send / capture / status / cancel -----------------------------
    async def test_web_ai_send_fill_only_without_watch(self):
        session = self.reset_cdp()
        status, body = await self.post("/api/discover/search/web-ai/send", {
            "site_id": "deepseek", "prompt": "请检索深度学习的奠基文献",
            "auto_send": False, "watch": False})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["send"]["status"], "filled")
        self.assertEqual(body["send"]["send_method"], "")
        self.assertEqual(body["watch"]["status"], "idle")
        self.assertEqual(session.sent,
                         [("Input.insertText", {"text": "请检索深度学习的奠基文献"})])
        self.assertEqual(self.factory_ports, [9333])

    async def test_web_ai_send_captcha_returns_409_and_cancel_resets(self):
        session = self.reset_cdp(
            focus={"found": False, "selector": "", "tag": ""},
            page={"url": "https://chat.deepseek.com/", "title": "Just a moment...",
                  "text": "Verify you are human"})
        status, body = await self.post("/api/discover/search/web-ai/send", {
            "site_id": "deepseek", "params": {"query": "deep learning"},
            "auto_send": True, "watch": True})
        self.assertEqual(status, 409, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["send"]["status"], "captcha_required")
        self.assertEqual(body["send"]["action"], "CAPTCHA_REQUIRED")
        self.assertEqual(body["watch"]["status"], "captcha_required")
        self.assertEqual(body["watch"]["error"], "E_WEB_AI_CAPTCHA")
        self.assertEqual(session.sent, [])

        status, snap = await self.get("/api/discover/search/web-ai/status")
        self.assertEqual(status, 200, snap)
        self.assertEqual(snap["status"], "captcha_required")
        self.assertFalse(snap["running"])

        status, idle = await self.post("/api/discover/search/web-ai/cancel", {})
        self.assertEqual(status, 200, idle)
        self.assertEqual(idle["status"], "idle")

    async def test_web_ai_send_errors(self):
        status, body = await self.post("/api/discover/search/web-ai/send",
                                       {"prompt": "hi"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_SITE_REQUIRED")
        status, body = await self.post("/api/discover/search/web-ai/send", {
            "site_id": "unknown-site", "prompt": "hi"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_WEB_AI_SITE_UNKNOWN")
        status, body = await self.post("/api/discover/search/web-ai/send", {
            "site_id": "deepseek"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_QUERY_REQUIRED")

    async def test_web_ai_send_starts_background_watch_and_can_be_cancelled(self):
        self.reset_cdp(scan={"url": "https://chat.deepseek.com/", "title": "DeepSeek",
                             "text": "", "pre_texts": []})
        status, body = await self.post("/api/discover/search/web-ai/send", {
            "site_id": "deepseek", "params": {"query": "deep learning"},
            "auto_send": True, "watch": True})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["send"]["status"], "sent")
        self.assertTrue(body["watch"]["running"])
        self.assertIn(body["watch"]["status"], ("waiting", "generating"))
        await asyncio.sleep(0.05)
        status, cancelled = await self.post("/api/discover/search/web-ai/cancel", {})
        self.assertEqual(status, 200, cancelled)
        self.assertEqual(cancelled["status"], "idle")
        self.assertFalse(cancelled["running"])

    async def test_web_ai_capture_imports_and_returns_409_on_redline(self):
        brief_id = await self._create_brief("deep learning")
        scan = {"url": "https://chat.deepseek.com/", "title": "DeepSeek",
                "text": "答案：\n" + ANSWER_TEXT, "pre_texts": [ANSWER_TEXT]}
        self.reset_cdp(scan=scan)
        with mock.patch("litman.server.search_api_helpers.verify_ai_search_result",
                        _fake_verify):
            status, body = await self.post("/api/discover/search/web-ai/capture", {
                "target_id": "T1", "site_id": "deepseek", "brief_id": brief_id})
            self.assertEqual(status, 200, body)
            self.assertTrue(body["ok"])
            self.assertTrue(body["imported"])
            self.assertEqual(body["session_id"], "sess-ai-1")
            self.assertEqual(body["capture"]["status"], "captured")
            self.assertEqual(body["history"]["source"], "web_ai")
            self.assertEqual(body["history"]["site_id"], "deepseek")

        status, snap = await self.get("/api/discover/search/web-ai/status")
        self.assertEqual(status, 200, snap)
        self.assertEqual(snap["status"], "imported")
        self.assertEqual(snap["session_id"], "sess-ai-1")
        saved = ai.read_search_brief(self.root, brief_id)
        self.assertEqual(saved["submitted_session_id"], "sess-ai-1")

        status, skipped = await self.post("/api/discover/search/web-ai/capture", {
            "target_id": "T1", "site_id": "deepseek", "brief_id": brief_id,
            "import": False})
        self.assertEqual(status, 200, skipped)
        self.assertFalse(skipped["imported"])
        self.assertEqual(skipped["capture"]["status"], "captured")

        self.reset_cdp(scan={"url": "https://chat.deepseek.com/",
                             "title": "Just a moment...",
                             "text": "Verify you are human", "pre_texts": []})
        status, blocked = await self.post("/api/discover/search/web-ai/capture", {
            "target_id": "T1", "site_id": "deepseek", "brief_id": brief_id})
        self.assertEqual(status, 409, blocked)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["capture"]["status"], "captcha_required")
        self.assertEqual(blocked["error"], "E_WEB_AI_CAPTCHA")

        status, unknown = await self.post("/api/discover/search/web-ai/capture", {
            "site_id": "unknown-site"})
        self.assertEqual(status, 400, unknown)
        self.assertEqual(unknown["error"], "E_WEB_AI_SITE_UNKNOWN")

    # -- open-cnki -----------------------------------------------------------
    async def test_open_cnki_uses_query_or_params_and_requires_input(self):
        query = "SU='deep learning'"
        session = self.reset_cdp(targets=[_target("T1", "about:blank")])
        status, body = await self.post("/api/discover/search/open-cnki", {
            "cnki_query": query})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "opened")
        self.assertEqual(body["url"], cdp.CNKI_SEARCH_URL + quote(query, safe=""))
        self.assertEqual(session.navigated, [body["url"]])

        status, by_params = await self.post("/api/discover/search/open-cnki", {
            "params": {"query": "deep learning", "year_from": 2020}})
        self.assertEqual(status, 200, by_params)
        self.assertTrue(by_params["url"].startswith(cdp.CNKI_SEARCH_URL))

        status, empty = await self.post("/api/discover/search/open-cnki", {})
        self.assertEqual(status, 400, empty)
        self.assertEqual(empty["error"], "E_QUERY_REQUIRED")


if __name__ == "__main__":
    unittest.main()
