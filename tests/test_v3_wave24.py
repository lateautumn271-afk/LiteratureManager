"""V3.5.0 Wave 24：侧栏 Agent 裁决、DOFE_LLM_CMD 退役、技能与前端契约。

这一波的重心不是"新增一个接口"，而是**把裁决从进程里搬到用户眼前**，同时不放宽
任何一道门。四组断言，各守一条底线：

1. **ADR-0002 的硬门只在一个地方。** Class A 的 DOI 必须在真实候选白名单内；作者
   不一致时必须题名 ≥0.98 + 年份差 0 + 卷页一致三项同时成立；Class B 的 DOI 必须
   由注册机构活着返回记录。任何一条不成立都是 ``blocked``，绝不降级采纳。
2. **裸 JSON 绕不过去。** 手写 ``adjudicate_result.json`` 而没有 ``validated: true``
   时，读取端会就地重新过一遍门——"模型说它是真的"永远不等于"注册机构确认过"。
3. **旧的子进程裁决整条退役。** ``doi_llm.py`` 不存在、``DOFE_LLM_CMD`` 不再被读取、
   ``run_discovery`` 只保留一个诚实答复（``retired: True``）、CLI 的 ``--llm`` 消失。
4. **前端与技能讲同一套话。** 页面有开关、按钮、2.5 秒轮询、摘要条与「应用到列表」；
   ``reference-adjudication`` 技能 MCP 优先、CLI 兜底，且不写死任何本机路径。

全程离线：注册机构一律用注入的 ``lookup_fn`` 顶替，没有真实网络。
"""

from __future__ import annotations

import inspect
import json
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import litman  # noqa: E402
# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402
# Wave 50B-2 把 DiscoverPage.tsx 拆进 pages/discover/，读页面要按编译器同形内联。
from tests.ui_source import read_page_source  # noqa: E402
from litman.discovery import adjudication as adj  # noqa: E402
from litman.discovery import doi_service  # noqa: E402
from litman.mcp import tools as mcp_tools  # noqa: E402
from litman.mcp.tools import ToolContext, ToolError  # noqa: E402

ADJ_SRC = SRC / "litman" / "discovery" / "adjudication.py"
DOI_LLM = SRC / "litman" / "discovery" / "doi_llm.py"
HEALTH = SRC / "litman" / "discovery" / "health.py"
CLI = SRC / "litman" / "cli.py"
PIPELINE_MANAGER = SRC / "litman" / "server" / "pipeline_manager.py"
SKILL = REPO / "skills" / "reference-adjudication" / "SKILL.md"

UI = REPO / "ui" / "src"
UI_DISCOVER = UI / "pages" / "DiscoverPage.tsx"
UI_APP = UI / "App.tsx"
UI_API = UI / "api.ts"
UI_TYPES = UI / "types.ts"
UI_EN = UI / "i18n" / "en.ts"
UI_HELP = UI / "pages" / "HelpPage.tsx"
UI_CARD = UI / "components" / "McpCard.tsx"
UI_PKG = REPO / "ui" / "package.json"

#: 与 Wave 17~23 同一条规矩：个人路径一律片段拼接，仓库里拼不出完整路径。
LEAK_PATTERNS = (
    "C:" + "\\" + "Users" + "\\" + "Me" + "teor",
    "C:/" + "Users" + "/" + "Me" + "teor",
    "E:" + "\\" + "Soft" + "wares",
    "F:" + "\\" + "Papers" + "Back",
    "__" + "Matters" + "__",
)


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


def _candidate(doi="10.1038/nature14539", *, title="Deep learning", authors=None,
               year=2015, venue="Nature", volume="521", pages="436-444",
               title_score=0.99, author_ok=True, year_gap=0):
    return {"doi": doi, "title": title,
            "authors": list(authors or ["Yann LeCun", "Yoshua Bengio"]),
            "year": year, "venue": venue, "volume": volume, "pages": pages,
            "kind": "ARTICLE", "source": "crossref",
            "title_score": title_score, "author_ok": author_ok,
            "year_gap": year_gap, "type_ok": True}


def _decide_record(row_id="r0001", *, candidates=None, status="review",
                   volume="521", pages="436-444"):
    return {"row_id": row_id, "confirmation_status": status,
            "raw_citation": "LeCun Y, Bengio Y, Hinton G. Deep learning."
                            " Nature, 2015, 521(7553): 436-444.",
            "title": "Deep learning", "authors": ["Yann LeCun"],
            "year": 2015, "journal": "Nature", "volume": volume, "pages": pages,
            "candidates": [_candidate()] if candidates is None else candidates}


def _recover_record(row_id="r0002", *, status="not_found"):
    return {"row_id": row_id, "confirmation_status": status,
            "raw_citation": "Somebody. A paper about nothing. 2019.",
            "title": "A paper about nothing", "authors": ["Somebody"],
            "year": 2019, "candidates": []}


def _registry(doi, *, title="Deep learning", authors=("Yann LeCun",)):
    return {"doi": doi, "title": title, "authors": list(authors), "year": 2015,
            "journal": "Nature", "volume": "521", "pages": "436-444",
            "kind": "ARTICLE"}


class _Root:
    """一个只装 ``staging_discovery/`` 的最小便携根。"""

    def __init__(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "portable"
        self.root.mkdir(parents=True, exist_ok=True)

    def cleanup(self) -> None:
        self._tmp.cleanup()

    def prepare(self, records, **kwargs):
        kwargs.setdefault("enrich_abstracts", False)
        return adj.prepare_adjudication_batch(self.root, records, **kwargs)

    def submit(self, batch_id, decisions, **kwargs):
        return adj.validate_and_save_adjudication(self.root, batch_id, decisions, **kwargs)


# --------------------------------------------------------------------------- #
# 1. ADR-0002 纯规则
# --------------------------------------------------------------------------- #


class PureRules(unittest.TestCase):
    def test_constants_are_stable(self):
        self.assertEqual(adj.REQUEST_SCHEMA, "lm.adjudicate_request.v1")
        self.assertEqual(adj.RESULT_SCHEMA, "lm.adjudicate_result.v1")
        self.assertEqual(adj.REQUEST_FILENAME, "adjudicate_request.json")
        self.assertEqual(adj.RESULT_FILENAME, "adjudicate_result.json")
        self.assertEqual(adj.MAX_BATCH_ITEMS, 100)
        self.assertEqual(adj.MAX_CANDIDATES_PER_ITEM, 5)
        self.assertEqual(adj.MAX_ANCHORS, 8)

    def test_override_needs_all_three_pieces_of_evidence(self):
        parsed = {"volume": "521", "pages": "436-444"}
        ok = _candidate(author_ok=False)
        self.assertTrue(adj.override_allowed(parsed, ok))

        listed = _candidate(author_ok=None)
        self.assertTrue(adj.override_allowed(parsed, listed))

        self.assertFalse(adj.override_allowed(parsed, _candidate(title_score=0.97,
                                                                author_ok=False)))
        self.assertFalse(adj.override_allowed(parsed, _candidate(year_gap=1,
                                                                author_ok=False)))
        self.assertFalse(adj.override_allowed({"volume": "999", "pages": "1-2"},
                                              ok))
        # 没有 ``author_ok: false`` 的候选本来就没有冲突要推翻：这里返回 True 是
        # "不需要推翻"，不是"允许无证据采纳"。真正的门在 ``validate_and_save`` 里。
        self.assertTrue(adj.override_allowed(parsed, {}))

    def test_verify_registry_doi_never_invents_a_record(self):
        self.assertIsNone(adj.verify_registry_doi("not-a-doi"))
        # 注册机构"返回了"却没有题名也没有作者：等于查不到。
        self.assertIsNone(adj.verify_registry_doi(
            "10.1038/nature14539", lookup_fn=lambda doi: {"doi": doi}))
        verified = adj.verify_registry_doi(
            "10.1038/nature14539", lookup_fn=_registry)
        self.assertEqual(verified["doi"], "10.1038/nature14539")
        self.assertEqual(verified["source"], "registry")
        self.assertEqual(verified["first_author_family"], "LeCun")


# --------------------------------------------------------------------------- #
# 2. 请求批次
# --------------------------------------------------------------------------- #


class PrepareBatch(unittest.TestCase):
    def setUp(self):
        self.box = _Root()
        self.addCleanup(self.box.cleanup)

    def test_only_pending_rows_enter_the_batch(self):
        out = self.box.prepare([
            _decide_record("r0001"),
            {"row_id": "r0002", "confirmation_status": "confirmed",
             "title": "Already fine", "doi": "10.1/ok"},
            _recover_record("r0003"),
        ])
        self.assertEqual(out["total"], 2)
        self.assertEqual(out["decide_count"], 1)
        self.assertEqual(out["recover_count"], 1)
        payload = json.loads(Path(out["request_path"]).read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], adj.REQUEST_SCHEMA)
        self.assertEqual(payload["batch_id"], out["batch_id"])
        self.assertEqual([item["row_id"] for item in payload["items"]],
                         ["r0001", "r0003"])
        self.assertNotIn("r0002", json.dumps(payload))

    def test_anchors_come_from_confirmed_titles(self):
        out = self.box.prepare([
            {"row_id": "r0001", "confirmation_status": "confirmed",
             "title": "A confirmed paper"},
            _decide_record("r0002"),
        ])
        payload = json.loads(Path(out["request_path"]).read_text(encoding="utf-8"))
        self.assertEqual(payload["anchors"], ["A confirmed paper"])

    def test_candidates_without_a_legal_doi_are_dropped(self):
        out = self.box.prepare([_decide_record(candidates=[
            _candidate(doi="10.1038/ok"),
            {"doi": "", "title": "no doi"},
            {"doi": "not-a-doi", "title": "broken"},
        ])])
        payload = json.loads(Path(out["request_path"]).read_text(encoding="utf-8"))
        candidates = payload["items"][0]["candidates"]
        self.assertEqual([item["doi"] for item in candidates], ["10.1038/ok"])

    def test_candidates_and_items_are_capped(self):
        many = [_candidate(doi="10.1/%d" % index, title_score=0.5)
                for index in range(9)]
        out = self.box.prepare([_decide_record(candidates=many)] +
                               [_recover_record("r%04d" % index) for index in range(120)])
        payload = json.loads(Path(out["request_path"]).read_text(encoding="utf-8"))
        self.assertEqual(len(payload["items"]), adj.MAX_BATCH_ITEMS)
        self.assertLessEqual(len(payload["items"][0]["candidates"]),
                             adj.MAX_CANDIDATES_PER_ITEM)

    def test_prompt_teaches_mcp_first_with_cli_fallback(self):
        out = self.box.prepare([_decide_record(), _recover_record()],
                               source_name="batch.pdf")
        prompt = out["prompt"]
        for needle in ("reference-adjudication", "litman_get_adjudication_batch",
                       "litman_submit_adjudication", "adjudicate-show",
                       "adjudicate-submit", out["batch_id"]):
            self.assertIn(needle, prompt)

    def test_request_is_written_atomically_under_staging(self):
        out = self.box.prepare([_decide_record()])
        path = Path(out["request_path"])
        self.assertEqual(path.parent.name, "staging_discovery")
        self.assertEqual(path.name, adj.REQUEST_FILENAME)
        self.assertFalse(path.with_name(path.name + ".tmp").exists())


class ReadRequest(unittest.TestCase):
    def setUp(self):
        self.box = _Root()
        self.addCleanup(self.box.cleanup)

    def test_missing_batch_is_a_normal_state(self):
        payload = adj.read_adjudication_request(self.box.root)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["found"])
        self.assertEqual(payload["items"], [])
        self.assertIn("还没有裁决请求", payload["reason"])

    def test_paging_and_batch_matching(self):
        out = self.box.prepare([_recover_record("r%04d" % index) for index in range(6)])
        page = adj.read_adjudication_request(self.box.root, batch_id=out["batch_id"],
                                             offset=2, limit=3)
        self.assertTrue(page["found"])
        self.assertEqual(page["total"], 6)
        self.assertEqual([item["row_id"] for item in page["items"]],
                         ["r0002", "r0003", "r0004"])
        self.assertEqual(page["counts"]["recover"], 6)

        stale = adj.read_adjudication_request(self.box.root, batch_id="adj-old")
        self.assertFalse(stale["found"])
        self.assertEqual(stale["reason"], "batch_id 不匹配")
        self.assertEqual(stale["batch_id"], out["batch_id"])


# --------------------------------------------------------------------------- #
# 3. 提交：每一道门
# --------------------------------------------------------------------------- #


class SubmitGates(unittest.TestCase):
    def setUp(self):
        self.box = _Root()
        self.addCleanup(self.box.cleanup)

    def _decide_batch(self, **kwargs):
        return self.box.prepare([_decide_record(**kwargs)])

    def test_doi_outside_the_whitelist_is_blocked(self):
        out = self._decide_batch()
        saved = self.box.submit(out["batch_id"], [
            {"row_id": "r0001", "doi": "10.9999/elsewhere", "reason": "我在别处搜到的"},
        ])
        decision = saved["decisions"][0]
        self.assertEqual(decision["verdict"], "blocked")
        self.assertIsNone(decision["doi"])
        self.assertIn("不在真实候选列表中", decision["reason"])
        self.assertEqual(saved["summary"]["blocked"], 1)
        self.assertEqual(saved["summary"]["confirmed"], 0)

    def test_author_mismatch_without_full_evidence_is_blocked(self):
        out = self._decide_batch(candidates=[
            _candidate(author_ok=False, title_score=0.91, year_gap=2)])
        saved = self.box.submit(out["batch_id"], [
            {"row_id": "r0001", "doi": "10.1038/nature14539", "reason": "看起来像"}])
        self.assertEqual(saved["decisions"][0]["verdict"], "blocked")
        self.assertIn("三项未同时一致", saved["decisions"][0]["reason"])

    def test_author_mismatch_with_full_evidence_is_confirmed_with_override(self):
        out = self._decide_batch(candidates=[_candidate(author_ok=False)])
        saved = self.box.submit(out["batch_id"], [
            {"row_id": "r0001", "doi": "10.1038/nature14539",
             "reason": "作者写法不同，题名/卷页/年份一致"}])
        decision = saved["decisions"][0]
        self.assertEqual(decision["verdict"], "confirmed")
        self.assertTrue(decision["override_used"])
        self.assertEqual(decision["metadata"]["title"], "Deep learning")
        self.assertEqual(decision["metadata"]["journal"], "Nature")

    def test_metadata_comes_from_the_server_side_record_not_the_model(self):
        out = self._decide_batch()
        saved = self.box.submit(out["batch_id"], [
            {"row_id": "r0001", "doi": "10.1038/nature14539",
             "title": "模型胡写的标题", "reason": "一致"}])
        self.assertNotIn("模型胡写的标题",
                         json.dumps(saved["decisions"][0]["metadata"],
                                    ensure_ascii=False))

    def test_class_b_needs_a_live_registry_record(self):
        out = self.box.prepare([_recover_record()])
        blocked = self.box.submit(out["batch_id"], [
            {"row_id": "r0002", "doi": "10.1038/nature14539", "reason": "查到了"}],
            lookup_fn=lambda doi: None)
        self.assertEqual(blocked["decisions"][0]["verdict"], "blocked")
        self.assertIn("注册机构无法核验", blocked["decisions"][0]["reason"])

        saved = self.box.submit(out["batch_id"], [
            {"row_id": "r0002", "doi": "10.1038/nature14539", "reason": "查到了"}],
            lookup_fn=_registry)
        decision = saved["decisions"][0]
        self.assertEqual(decision["verdict"], "confirmed")
        self.assertTrue(decision["recovered"])
        self.assertEqual(saved["summary"]["recovered"], 1)
        self.assertEqual(decision["metadata"]["journal"], "Nature")

    def test_class_b_bad_doi_shape_is_blocked_before_any_lookup(self):
        out = self.box.prepare([_recover_record()])
        calls = []
        saved = self.box.submit(out["batch_id"], [
            {"row_id": "r0002", "doi": "https://example.org/paper"},
        ], lookup_fn=lambda doi: calls.append(doi) or _registry(doi))
        self.assertEqual(saved["decisions"][0]["verdict"], "blocked")
        self.assertIn("形状不合法", saved["decisions"][0]["reason"])
        self.assertEqual(calls, [])

    def test_null_doi_is_rejected_not_confirmed(self):
        out = self._decide_batch()
        for token in (None, "", "null", "N/A"):
            saved = self.box.submit(out["batch_id"], [
                {"row_id": "r0001", "doi": token, "reason": "找不到同一著作"}])
            self.assertEqual(saved["decisions"][0]["verdict"], "rejected", token)
            self.assertIsNone(saved["decisions"][0]["doi"])
            self.assertEqual(saved["summary"]["rejected"], 1)

    def test_unknown_and_duplicate_rows_are_ignored(self):
        out = self._decide_batch()
        saved = self.box.submit(out["batch_id"], [
            {"row_id": "r0001", "doi": "10.1038/nature14539", "reason": "一致"},
            {"row_id": "r0001", "doi": "10.9999/second", "reason": "重复"},
            {"row_id": "r9999", "doi": "10.1038/nature14539", "reason": "不存在"},
        ])
        self.assertEqual(saved["summary"]["decided"], 1)
        self.assertEqual(saved["summary"]["ignored"], 2)
        payload = json.loads(Path(saved["result_path"]).read_text(encoding="utf-8"))
        self.assertEqual(sorted(payload["ignored_row_ids"]), ["r0001", "r9999"])
        self.assertEqual(len(payload["decisions"]), 1)

    def test_batch_mismatch_is_an_error_not_a_silent_write(self):
        out = self._decide_batch()
        with self.assertRaises(adj.AdjudicationError) as raised:
            self.box.submit("adj-other", [{"row_id": "r0001", "doi": "10.1038/x"}])
        self.assertEqual(raised.exception.code, "E_ADJUDICATE_BATCH")
        self.assertTrue((Path(out["request_path"]).parent / adj.REQUEST_FILENAME).is_file())

    def test_result_file_is_validated_and_summarised(self):
        out = self._decide_batch()
        self.box.submit(out["batch_id"], [
            {"row_id": "r0001", "doi": "10.1038/nature14539", "reason": "一致"}])
        payload = json.loads(
            (Path(out["request_path"]).parent / adj.RESULT_FILENAME)
            .read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], adj.RESULT_SCHEMA)
        self.assertIs(payload["validated"], True)
        self.assertEqual(payload["summary"]["total"], 1)
        self.assertEqual(payload["summary"]["confirmed"], 1)


class ResultRevalidation(unittest.TestCase):
    """手写结果文件必须被就地重新过门——这是本模块最重要的一条兜底。"""

    def setUp(self):
        self.box = _Root()
        self.addCleanup(self.box.cleanup)

    def test_raw_json_without_validated_flag_is_re_gated(self):
        out = self.box.prepare([_decide_record()])
        result_path = Path(out["request_path"]).parent / adj.RESULT_FILENAME
        result_path.write_text(json.dumps({
            "schema": adj.RESULT_SCHEMA,
            "batch_id": out["batch_id"],
            "summary": {"total": 1, "confirmed": 1},
            "decisions": [{"row_id": "r0001", "verdict": "confirmed",
                           "doi": "10.9999/handwritten"}],
        }), encoding="utf-8")

        payload = adj.read_adjudication_result(self.box.root)
        self.assertTrue(payload["found"])
        self.assertTrue(payload["auto_validated"])
        self.assertEqual(payload["decisions"][0]["verdict"], "blocked")
        self.assertEqual(payload["summary"]["confirmed"], 0)

        on_disk = json.loads(result_path.read_text(encoding="utf-8"))
        self.assertIs(on_disk["validated"], True)

    def test_validated_result_is_not_touched(self):
        out = self.box.prepare([_decide_record()])
        self.box.submit(out["batch_id"], [
            {"row_id": "r0001", "doi": "10.1038/nature14539", "reason": "一致"}])
        payload = adj.read_adjudication_result(self.box.root,
                                               batch_id=out["batch_id"])
        self.assertTrue(payload["found"])
        self.assertFalse(payload["auto_validated"])
        self.assertEqual(payload["decisions"][0]["verdict"], "confirmed")

        missing = adj.read_adjudication_result(self.box.root, batch_id="adj-old")
        self.assertFalse(missing["found"])
        self.assertEqual(missing["reason"], "batch_id 不匹配")

    def test_no_result_file_is_a_normal_state(self):
        payload = adj.read_adjudication_result(self.box.root)
        self.assertFalse(payload["found"])
        self.assertEqual(payload["decisions"], [])
        self.assertIn("还没有提交", payload["reason"])


# --------------------------------------------------------------------------- #
# 4. 退役
# --------------------------------------------------------------------------- #


class Retirement(unittest.TestCase):
    def test_legacy_llm_module_is_gone(self):
        self.assertFalse(DOI_LLM.exists())

    def test_no_module_reads_the_legacy_env_var(self):
        for path in sorted((SRC / "litman").rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            self.assertNotIn("ENV_LLM_CMD", text, path)
            self.assertNotIn("DOFE_LLM_CMD\"", text, path)
        self.assertNotIn("ENV_LLM_CMD", HEALTH.read_text(encoding="utf-8"))

    def test_health_only_reports_the_optional_s2_key(self):
        from litman.discovery import health

        status = health.detect_dofe_env_status()
        self.assertEqual(set(status), {"s2_key_configured", "optional"})

    def test_settings_lost_every_llm_switch(self):
        fields = set(inspect.signature(doi_service.Settings).parameters)
        for name in ("use_llm", "use_llm_confirm", "use_llm_fallback",
                     "llm_confirm_min_score", "llm_fallback_max_dois"):
            self.assertNotIn(name, fields)
        self.assertIn("use_openalex", fields)

    def test_orchestrator_answers_the_old_field_honestly(self):
        from litman.pipeline import orchestrator

        retired = orchestrator._llm_retired()
        self.assertFalse(retired["requested"])
        self.assertFalse(retired["applied"])
        self.assertTrue(retired["retired"])
        self.assertIn("侧栏 Agent", retired["reason"])
        self.assertFalse(hasattr(orchestrator, "doi_v7_confirm"))

    def test_run_discovery_keeps_the_parameter_but_never_acts_on_it(self):
        from litman.pipeline import orchestrator

        signature = inspect.signature(orchestrator.run_discovery)
        self.assertIn("use_llm", signature.parameters)
        self.assertFalse(signature.parameters["use_llm"].default)
        source = inspect.getsource(orchestrator.run_discovery)
        self.assertNotIn("doi_v7_confirm", source)
        self.assertIn("_llm_retired()", source)

    def test_cli_dropped_the_flag_and_gained_two_commands(self):
        import argparse

        from litman import cli

        parser = cli.build_parser()
        subparsers = next(action for action in parser._actions
                          if isinstance(action, argparse._SubParsersAction))
        choices = subparsers.choices
        for command in ("discover", "pipeline"):
            dests = {action.dest for action in choices[command]._actions}
            self.assertNotIn("llm", dests, command)
        for name in ("adjudicate-show", "adjudicate-submit"):
            self.assertIn(name, choices)
        shown = parser.parse_args(["adjudicate-show", "--json"])
        self.assertEqual(shown.func.__name__, "cmd_adjudicate_show")
        submitted = parser.parse_args(
            ["adjudicate-submit", "--file", "d.json", "--batch-id", "b1"])
        self.assertEqual(submitted.func.__name__, "cmd_adjudicate_submit")

    def test_server_routes_are_registered(self):
        text = PIPELINE_MANAGER.read_text(encoding="utf-8")
        for route in ('"/api/discover/adjudicate/prepare"',
                      '"/api/discover/adjudicate/result"',
                      '"/api/discover/adjudicate/submit"'):
            self.assertIn(route, text)
        for handler in ("_adjudicate_prepare", "_adjudicate_result",
                        "_adjudicate_submit"):
            self.assertIn("async def %s(" % handler, text)


# --------------------------------------------------------------------------- #
# 5. MCP 工具（12 → 14）
# --------------------------------------------------------------------------- #


class McpTools(unittest.TestCase):
    def setUp(self):
        self.box = _Root()

    def tearDown(self):
        self.box.cleanup()

    def test_seventeen_tools_and_the_adjudication_ones(self):
        names = [tool.name for tool in mcp_tools.TOOLS]
        self.assertEqual(len(names), 17)
        self.assertIn("litman_get_adjudication_batch", names)
        self.assertIn("litman_submit_adjudication", names)
        self.assertIn("litman_get_search_brief", names)
        self.assertIn("litman_search_academic", names)
        self.assertIn("litman_submit_search_result", names)
        self.assertTrue(mcp_tools.TOOL_MAP["litman_get_adjudication_batch"].readonly)
        self.assertFalse(mcp_tools.TOOL_MAP["litman_submit_adjudication"].readonly)
        for hint in mcp_tools.FORBIDDEN_TOOL_HINTS:
            self.assertNotIn(hint, " ".join(names).casefold())

    def test_submit_schema_forbids_nothing_but_needs_two_fields(self):
        tool = mcp_tools.TOOL_MAP["litman_submit_adjudication"]
        self.assertEqual(tool.input_schema["required"], ["batch_id", "decisions"])
        described = tool.describe()
        self.assertFalse(described["annotations"]["destructiveHint"])
        self.assertFalse(described["annotations"]["readOnlyHint"])

    def test_read_batch_tool_reports_absence_as_data(self):
        ctx = ToolContext(self.box.root)
        payload = mcp_tools.get_adjudication_batch(ctx, {})
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["found"])

    def test_submit_tool_runs_the_same_gates(self):
        out = self.box.prepare([_decide_record()])
        ctx = ToolContext(self.box.root)
        payload = mcp_tools.submit_adjudication(ctx, {
            "batch_id": out["batch_id"],
            "offline": True,
            "decisions": [{"row_id": "r0001", "doi": "10.1038/nature14539",
                           "reason": "一致"}],
        })
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["wrote_library"])
        self.assertEqual(payload["summary"]["confirmed"], 1)

    def test_submit_tool_refuses_missing_arguments(self):
        ctx = ToolContext(self.box.root)
        with self.assertRaises(ToolError) as raised:
            mcp_tools.submit_adjudication(ctx, {"decisions": []})
        self.assertEqual(raised.exception.code, "E_BATCH_REQUIRED")
        with self.assertRaises(ToolError) as raised:
            mcp_tools.submit_adjudication(ctx, {"batch_id": "b1"})
        self.assertEqual(raised.exception.code, "E_DECISIONS_REQUIRED")


# --------------------------------------------------------------------------- #
# 6. 技能与前端契约
# --------------------------------------------------------------------------- #


class SkillContract(unittest.TestCase):
    def setUp(self):
        self.text = SKILL.read_text(encoding="utf-8")

    def test_frontmatter_is_complete(self):
        self.assertTrue(self.text.startswith("---\n"))
        header = self.text.split("---", 2)[1]
        for line in ("name: reference-adjudication", "version: 4.5.0",
                     "license: internal",
                     "targets: [codebuddy, codex, claude]"):
            self.assertIn(line, header)

    def test_it_teaches_mcp_first_and_keeps_the_cli_fallback(self):
        for needle in ("litman_get_adjudication_batch",
                       "litman_submit_adjudication",
                       "adjudicate-show", "adjudicate-submit"):
            self.assertIn(needle, self.text)
        self.assertLess(self.text.index("litman_get_adjudication_batch"),
                        self.text.index("adjudicate-show"))

    def test_it_states_both_classes_and_the_hard_gates(self):
        for needle in ("Class A", "Class B", "ADR-0002", "0.98", "blocked"):
            self.assertIn(needle, self.text)
        self.assertIn("绝不猜", self.text)
        self.assertIn("作者不一致", self.text)

    def test_no_hardcoded_machine_paths(self):
        for pattern in LEAK_PATTERNS:
            self.assertNotIn(pattern, self.text)
        self.assertNotIn("C:\\", self.text)
        self.assertNotIn("/home/", self.text)

    def test_skill_sync_discovers_it(self):
        from litman.server.skill_sync import list_bundled_skills

        names = {entry["name"] for entry in list_bundled_skills(REPO)}
        self.assertEqual(names, {"campus-literature-download",
                                 "literature-discovery",
                                 "literature-search",
                                 "reference-adjudication"})


class FrontendContract(unittest.TestCase):
    def setUp(self):
        self.discover = read_page_source(UI_DISCOVER)
        self.app = UI_APP.read_text(encoding="utf-8")
        self.api = UI_API.read_text(encoding="utf-8")
        self.types = read_types(UI_TYPES)
        self.en = UI_EN.read_text(encoding="utf-8")

    def test_app_hands_the_terminal_prompt_to_the_page(self):
        self.assertIn("onSendToTerminal={sendPromptToTerminal}", self.app)
        self.assertIn("onSendToTerminal: (prompt: string) => Promise<void>",
                      self.discover)

    def test_page_exposes_toggle_button_and_polling(self):
        self.assertIn("解析后自动唤起侧栏裁决", self.discover)
        self.assertIn("侧栏 Agent 裁决（{n} 条待核实）", self.discover)
        self.assertIn("2500", self.discover)
        self.assertIn("api.adjudicatePrepare", self.discover)
        self.assertIn("api.adjudicateResult", self.discover)

    def test_page_shows_every_verdict_bucket(self):
        for needle in ("确认 {ok}", "恢复 {recovered}", "拒绝 {rejected}",
                       "拦截 {blocked}", "应用到列表", "忽略"):
            self.assertIn(needle, self.discover)
        self.assertIn('decided_by: "llm"', self.discover)
        self.assertIn('tier: "B"', self.discover)
        self.assertIn("adjudication_reason", self.discover)

    def test_undo_keeps_the_pristine_snapshot(self):
        # 应用裁决只改 records，不动 pristine，撤销才回得去。
        start = self.discover.index("const applyAdjudication")
        end = self.discover.index("const dismissAdjudication")
        body = self.discover[start:end]
        self.assertIn("setRecords", body)
        self.assertNotIn("setPristine", body)

    def test_api_and_types_gained_the_three_calls(self):
        for path in ("/api/discover/adjudicate/prepare",
                     "/api/discover/adjudicate/result",
                     "/api/discover/adjudicate/submit"):
            self.assertIn(path, self.api)
        self.assertIn("adjudicatePrepare", self.api)
        self.assertIn("adjudicateResult", self.api)
        self.assertIn("adjudicateSubmit", self.api)
        for name in ("AdjudicationPreparePayload", "AdjudicationResultPayload",
                     "AdjudicationDecision", "AdjudicationItem",
                     "AdjudicationCandidate"):
            self.assertIn("export interface %s" % name, self.types)
        self.assertIn("adjudication_reason?: string;", self.types)

    def test_english_dictionary_covers_the_new_strings(self):
        for key in ("解析后自动唤起侧栏裁决",
                    "侧栏 Agent 裁决（{n} 条待核实）",
                    "Agent 已裁决：确认 {ok} · 恢复 {recovered} · 拒绝 {rejected} · 拦截 {blocked}",
                    "应用到列表", "忽略", "已自动复核",
                    "Agent 裁决理由", "撤销 Agent 确认，回到解析结果",
                    "裁决批次已就绪：{n} 条（择一 {d} / 补 DOI {r}）",
                    "写裁决批次失败"):
            self.assertIn('"%s"' % key, self.en)

    def test_help_page_and_mcp_card_follow_the_change(self):
        help_text = UI_HELP.read_text(encoding="utf-8")
        self.assertIn("侧栏 Agent 裁决（替代旧的进程内 LLM）", help_text)
        self.assertIn("reference-adjudication", help_text)
        self.assertIn("17", UI_CARD.read_text(encoding="utf-8"))
        self.assertIn("17 个工具", self.api)


class Version(unittest.TestCase):
    def test_three_places_agree_on_the_current_release(self):
        # Wave 27 推到 4.0.0；断言的是"三处一致"，版本号本身由打包验收守。
        self.assertEqual(litman.__version__, "4.5.0")
        project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(project["project"]["version"], "4.5.0")
        self.assertIn("v4.0", project["project"]["description"])
        package = json.loads(UI_PKG.read_text(encoding="utf-8"))
        self.assertEqual(package["version"], "4.5.0")

    def test_packaging_test_asserts_the_current_number(self):
        text = (REPO / "tests" / "test_v30_m4_packaging_release.py").read_text(
            encoding="utf-8")
        self.assertIn('"4.5.0"', text)


class NoPrivatePathLeaks(unittest.TestCase):
    """红线：本波新增/改动的文本里不许出现任何本机个人路径。"""

    def test_sources_are_clean(self):
        targets = [ADJ_SRC, HEALTH, CLI, PIPELINE_MANAGER, SKILL,
                   UI_DISCOVER, UI_APP, UI_API, UI_TYPES, UI_EN, UI_HELP]
        for path in targets:
            text = path.read_text(encoding="utf-8")
            for pattern in LEAK_PATTERNS:
                self.assertNotIn(pattern, text, "%s contains %s" % (path.name, pattern))


if __name__ == "__main__":
    unittest.main()
