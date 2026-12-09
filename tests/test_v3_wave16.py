"""V3.2 Wave 16：开源改写的 discovery 技能 + ``lm.candidates.v1`` 一键入队。

六组契约，每组守一件事：

1. **技能是随包数据**：``skills/literature-discovery`` 三份文档存在、frontmatter
   合法、只靠环境变量定位、绝不出现开发机个人路径或 ``9222``，
   ``list_bundled_skills`` 同时发现两个技能，``TerminalManager`` 把它们投进
   ``.codebuddy`` / ``.claude`` / ``.agents`` 并注入 ``LITMAN_DISCOVERY_DIR``；
2. **清单解析不修不猜**：中英混排的 ``lm.candidates.v1`` 照实解析，错误 schema
   与 ``javascript:`` 一律拒绝，截断 DOI 丢弃但保留条目，``work_key`` 去重；
3. **导入只写元数据**：``works`` 落 ``abstract``/``external_ids``/``language``，
   建 ``CANDIDATE_IMPORT`` 作业与 ``job_items``，清单导出立刻能同时给出英文 DOI
   与中文非 DOI 条目；
4. **CLI 端到端**：``import-candidates --json`` 成功与失败都给出稳定错误码；
5. **GET /api/discovery/candidates** 三态（空 / 找到 / 非法）；
6. **POST /api/discovery/import-candidates** 端到端（含内联 payload 与不建作业）。

全程离线：没有网络请求，浏览器与 PATH 都是替身，临时根用完即删。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman import cli  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery.candidates import (  # noqa: E402
    CANDIDATES_SCHEMA,
    DEFAULT_CANDIDATES_FILENAME,
    DISCOVERY_SOURCE,
    STAGING_DISCOVERY_DIRNAME,
    CandidateError,
    find_latest_candidates,
    import_candidates_into_db,
    load_candidates_file,
    parse_candidates_payload,
    to_bib_records,
)
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.reporting import (  # noqa: E402
    export_unresolved_manifest,
    work_key_filename,
)
from litman.server import skill_sync  # noqa: E402
from litman.server.app import create_app  # noqa: E402
from litman.server.pty_manager import TerminalManager  # noqa: E402
from litman.server.skill_sync import (  # noqa: E402
    AGENT_SKILL_DIRS,
    list_bundled_skills,
)

SKILLS = REPO / "skills"
DISCOVERY_DIR = SKILLS / "literature-discovery"
DISCOVERY_MD = DISCOVERY_DIR / "SKILL.md"
REF_EN = DISCOVERY_DIR / "references" / "en-apis.md"
REF_CN = DISCOVERY_DIR / "references" / "cn-sources.md"
NOTICES = REPO / "THIRD_PARTY_NOTICES.md"
DOWNLOAD_SKILL = "campus-literature-download"
DISCOVERY_SKILL = "literature-discovery"

#: 开发机个人路径一律由片段拼出来，仓库本身也就不含可被扫描到的完整个人路径。
LEAK_PATTERNS = (
    "E:" + "\\" + "Softwares",
    "E:/" + "Softwares",
    "F:" + "\\" + "PapersBack",
    "F:/" + "PapersBack",
    "D:" + "\\" + "Downloads" + "\\" + "Papers",
    "C:" + "\\" + "Users" + "\\" + "Meteor",
    "C:/" + "Users" + "/" + "Meteor",
    "__" + "Matters" + "__",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 双语清单夹具（与技能文档里写给 Agent 的示例同形）
# --------------------------------------------------------------------------- #
EN_DOI = "10.1016/j.gep.2020.119064"
CN_KEY = "cnki:CNKI20240301"
CSTR_KEY = "cstr:32123.14.2024.0301"

BILINGUAL = {
    "schema": CANDIDATES_SCHEMA,
    "topic": "CRISPR 基因编辑 / CRISPR gene editing",
    "generated_at": "2026-12-09T02:00:00Z",
    "items": [
        {
            "doi": EN_DOI,
            "title": "A CRISPR-Cas9 screen identifies host factors for SARS-CoV-2",
            "authors": ["Jane Smith", "Wei Zhang"],
            "year": 2020,
            "journal": "Gene Expression Patterns",
            "abstract": "We performed a genome-wide screen and found three host factors.",
            "landing_url": "https://doi.org/" + EN_DOI,
            "kind": "ARTICLE",
            "notes": "OpenAlex W123456",
        },
        {
            # 中文、无 DOI、只有 CNKI 号：Wave 15 之后这必须是合法身份。
            "title": "基于CRISPR的基因编辑技术研究",
            "authors": "张三；李四",
            "year": "2024",
            "journal": "中国农业科学",
            "abstract": "综述了 CRISPR 在作物改良中的应用。",
            "external_ids": {"cnki_id": "CNKI20240301"},
            "cnki_url": "https://kns.cnki.net/kcms/detail/CNKI20240301.html",
            "language": "zh",
        },
        {
            # CSTR 号写在顶层而不是嵌套对象里：LLM 常这么写，必须照样认。
            "title": "水稻耐盐机制研究",
            "author": "王小明, 赵六",
            "year": 2023,
            "cstr": "32123.14.2024.0301",
            "language": "zh",
        },
    ],
}


def _payload(**overrides) -> dict:
    """深拷贝一份双语夹具，按需覆盖顶层字段。"""
    data = json.loads(json.dumps(BILINGUAL, ensure_ascii=False))
    data.update(overrides)
    return data


def _write_json(path: Path, payload, *, bom: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    path.write_text(("\ufeff" + text) if bom else text, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# 1. 随包技能文档与投影
# --------------------------------------------------------------------------- #
class DiscoverySkillDocs(unittest.TestCase):
    """技能是随包数据：文档在、frontmatter 合法、没有个人路径、没有 9222。"""

    @classmethod
    def setUpClass(cls):
        cls.text = _read(DISCOVERY_MD) if DISCOVERY_MD.is_file() else ""

    def test_the_three_files_and_the_notices_exist(self):
        for path in (DISCOVERY_MD, REF_EN, REF_CN, NOTICES):
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), "缺少 %s" % path)
                self.assertGreater(path.stat().st_size, 1500, "%s 过于单薄" % path.name)

    def test_frontmatter_matches_the_runtime_contract(self):
        meta = skill_sync.parse_skill_frontmatter(self.text)
        self.assertEqual(meta.get("name"), DISCOVERY_SKILL)
        self.assertGreater(len(meta.get("description", "")), 80,
                           "description 太短，Agent 无法判断何时该用该技能")
        self.assertEqual(meta.get("version"), "3.2.0")
        targets = meta.get("targets", "")
        for engine in ("codebuddy", "codex", "claude"):
            with self.subTest(engine=engine):
                self.assertIn(engine, targets, "frontmatter 没声明 target %s" % engine)

    def test_every_document_starts_with_a_heading(self):
        self.assertTrue(self.text.lstrip().startswith("---"))
        for path in (REF_EN, REF_CN):
            with self.subTest(reference=path.name):
                self.assertTrue(_read(path).startswith("# "),
                                "参考文档缺少一级标题")

    def test_the_skill_is_driven_by_environment_variables_only(self):
        for token in ("LITMAN_PORTABLE_ROOT", "LITMAN_CLI", "LITMAN_DISCOVERY_DIR",
                      "LITMAN_CHROME_PORT"):
            with self.subTest(token=token):
                self.assertIn(token, self.text, "技能没有声明 %s" % token)
        self.assertIn("$env:LITMAN_CLI", self.text, "命令必须走 $env:LITMAN_CLI")
        self.assertIn("& $env:LITMAN_CLI import-candidates", self.text)
        self.assertIn("candidates.json", self.text)

    def test_the_hand_off_schema_is_documented_verbatim(self):
        self.assertIn(CANDIDATES_SCHEMA, self.text)
        self.assertIn('"items"', self.text)
        # 身份键序与 candidates.py 一致，Agent 才知道该填哪个字段。
        for key in ("doi", "external_ids", "cnki_id", "cstr", "language"):
            with self.subTest(field=key):
                self.assertIn(key, self.text)
        self.assertIn("work key", self.text, "必须说明身份是怎么算出来的")

    def test_no_personal_path_leaks_anywhere(self):
        for path in (DISCOVERY_MD, REF_EN, REF_CN, NOTICES):
            text = _read(path)
            for fragment in LEAK_PATTERNS:
                with self.subTest(path=path.name, fragment=fragment):
                    self.assertNotIn(fragment, text,
                                     "仓库文件里出现了开发机个人路径")

    def test_the_chrome_port_is_9333_never_9222(self):
        """9222 只能作为"禁止使用"的反面出现，绝不能被当成默认值。"""
        cn = _read(REF_CN)
        self.assertIn("9333", cn)
        self.assertIn("LITMAN_CHROME_PORT", cn)
        self.assertIn('else { "9333" }', cn, "端口兜底必须是 9333")
        self.assertNotIn('else { "9222" }', cn)
        self.assertNotIn("$env:LITMAN_CHROME_PORT = \"9222\"", cn)
        for doc in (DISCOVERY_MD, REF_CN):
            self.assertNotIn("--remote-debugging-port=9222", _read(doc))
        self.assertIn("不碰 CDP 端口", cn, "必须显式写出 9222 为什么不能用")

    def test_no_bypass_and_scihub_is_only_the_gated_l2_fallback(self):
        """ADR-0005：影子库从"禁令"改成"带前置条件的最后备选"。

        旧断言要求任何一处提及都必须带否定词；新策略下它允许作为 L2 兜底出现，
        但必须与"最后备选 / L1 已穷尽 / 人工确认 / 从不自动抓取"绑定。禁令式的
        防绕过条款（验证码、UA、滑块）一个字都不能松。
        """
        joined = (self.text + _read(REF_EN) + _read(REF_CN)).casefold()
        for forbidden in ("绕过验证码", "solve the captcha", "自动拖动滑块",
                          "伪造 user-agent", "伪造user-agent"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, joined)
        mentions = [line for line in joined.splitlines() if "sci-hub" in line
                    or "scihub" in line]
        self.assertTrue(mentions, "必须显式写明影子库属于 L2 最后备选")
        for line in mentions:
            with self.subTest(line=line[:40]):
                self.assertTrue(
                    any(word in line for word in
                        ("last resort", "最后备选", "l2", "never", "not ",
                         "不碰", "不使用", "不要")),
                    "影子库出现在了既非 L2 兜底也非禁令的语境里")
        self.assertIn("l1", joined, "必须写明 L1 合法渠道优先")
        for required in ("no doi from memory", "live response"):
            with self.subTest(required=required):
                self.assertIn(required, joined)

    def test_the_reference_tables_cover_both_scripts(self):
        en = _read(REF_EN)
        for api in ("OpenAlex", "Crossref", "Semantic Scholar", "PubMed", "arXiv"):
            with self.subTest(api=api):
                self.assertIn(api, en, "英文参考表缺 %s" % api)
        self.assertIn("abstract_inverted_index", en)
        cn = _read(REF_CN)
        for platform in ("CNKI", "万方", "维普", "CSTR"):
            with self.subTest(platform=platform):
                self.assertIn(platform, cn)

    def test_third_party_notices_name_every_upstream(self):
        text = _read(NOTICES)
        for upstream in ("K-Dense-AI", "google-deepmind", "scholar-kit",
                         "paper-search-pro"):
            with self.subTest(upstream=upstream):
                self.assertIn(upstream, text, "致谢缺少 %s" % upstream)
        self.assertIn("MIT", text)
        self.assertIn("Apache", text)
        self.assertIn("did **not** vendor", text)


class BundledSkillDiscovery(unittest.TestCase):
    """两个技能必须同时被发现——只发现一个说明打包或命名出了问题。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.root.mkdir()
        shutil.copytree(SKILLS, self.root / "skills")

    def test_both_skills_are_listed(self):
        entries = list_bundled_skills(self.root)
        names = [entry["name"] for entry in entries]
        self.assertIn(DOWNLOAD_SKILL, names)
        self.assertIn(DISCOVERY_SKILL, names)
        self.assertEqual(names, sorted(names, key=str.casefold), "列表必须稳定排序")

    def test_the_discovery_entry_points_at_its_own_folder(self):
        entry = next(item for item in list_bundled_skills(self.root)
                     if item["name"] == DISCOVERY_SKILL)
        self.assertEqual(Path(entry["dir"]), self.root / "skills" / DISCOVERY_SKILL)
        self.assertEqual(Path(entry["skill_md"]),
                         self.root / "skills" / DISCOVERY_SKILL / "SKILL.md")
        self.assertGreater(len(entry["description"]), 80)


class _FakeProc:
    """ConPTY 子进程的最小替身：泵线程立刻放弃，argv/cwd/env 都留得下来。"""

    def __init__(self, argv, cwd, env, dimensions):
        self.argv = list(argv)
        self.cwd = str(cwd)
        self.env = dict(env)
        self.dimensions = dimensions
        self.written: list[str] = []
        self.exitstatus = 0

    def read(self, length=4096):
        return ""

    def isalive(self):
        return False

    def write(self, data):
        self.written.append(data)

    def setwinsize(self, rows, cols):
        return None

    def terminate(self, force=False):
        return None


class TerminalProjectsBothSkills(unittest.IsolatedAsyncioTestCase):
    """打开任意 Agent 引擎后，两个技能都要在 cwd 里，且清单落点已注入。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.root.mkdir()
        shutil.copytree(SKILLS, self.root / "skills")
        self.spawned: list[_FakeProc] = []

        def spawn(argv, cwd, env, cols, rows):
            proc = _FakeProc(argv, cwd, env, (rows, cols))
            self.spawned.append(proc)
            return proc

        manager = TerminalManager(self.root, PortableConfig(), spawn_factory=spawn)
        self.addCleanup(lambda: manager.close_all())
        self.manager = manager

    async def _open(self, preset="codex"):
        await asyncio.sleep(0)
        return self.manager.create_session(preset, 100, 30)

    async def test_both_skills_are_projected_into_every_agent_dir(self):
        await self._open("codex")
        for relative in AGENT_SKILL_DIRS:
            for skill in (DOWNLOAD_SKILL, DISCOVERY_SKILL):
                with self.subTest(agent_dir=relative, skill=skill):
                    self.assertTrue(
                        (self.root / Path(relative) / skill / "SKILL.md").is_file(),
                        "Agent 在 cwd 里找不到 %s" % skill)
            with self.subTest(agent_dir=relative, skill=DISCOVERY_SKILL):
                self.assertTrue(
                    (self.root / Path(relative) / DISCOVERY_SKILL
                     / "references" / "en-apis.md").is_file())

    async def test_the_discovery_inbox_is_injected(self):
        await self._open("codex")
        env = self.spawned[0].env
        self.assertEqual(env["LITMAN_DISCOVERY_DIR"],
                         str(self.root.resolve() / STAGING_DISCOVERY_DIRNAME))
        self.assertEqual(Path(env["LITMAN_DISCOVERY_DIR"]).name, "staging_discovery")
        # 固定的收件箱：与 LITMAN_STAGING_DIR（随 cwd 变）不同。
        self.assertNotEqual(env["LITMAN_DISCOVERY_DIR"], env["LITMAN_STAGING_DIR"])

    async def test_a_user_exported_inbox_wins(self):
        override = str(self.base / "my-inbox")
        with mock.patch.dict(os.environ, {"LITMAN_DISCOVERY_DIR": override}, clear=False):
            await self._open("claude")
        self.assertEqual(self.spawned[0].env["LITMAN_DISCOVERY_DIR"], override)

    async def test_the_plain_shell_tab_projects_nothing(self):
        await self._open("powershell")
        self.assertFalse((self.root / Path(AGENT_SKILL_DIRS[0])).exists(),
                         "纯 PowerShell 标签页不该做技能投影")


# --------------------------------------------------------------------------- #
# 2. 清单解析
# --------------------------------------------------------------------------- #
class CandidateParsing(unittest.TestCase):
    def test_a_bilingual_payload_keeps_every_item(self):
        parsed = parse_candidates_payload(_payload())
        self.assertEqual(parsed["schema"], CANDIDATES_SCHEMA)
        self.assertEqual(parsed["total"], 3)
        self.assertEqual(parsed["with_doi"], 1)
        self.assertEqual(parsed["without_doi"], 2)
        self.assertEqual(parsed["zh_count"], 2)
        self.assertEqual(parsed["en_count"], 1)
        self.assertEqual(parsed["skipped"], [])
        self.assertEqual(parsed["topic"], BILINGUAL["topic"])

    def test_identity_follows_the_database_key_order(self):
        parsed = parse_candidates_payload(_payload())
        keys = [item["work_key"] for item in parsed["items"]]
        self.assertEqual(keys, [EN_DOI, CN_KEY, CSTR_KEY])

    def test_language_is_derived_from_the_title_not_guessed(self):
        parsed = parse_candidates_payload(_payload())
        self.assertEqual([item["language"] for item in parsed["items"]],
                         ["en", "zh", "zh"])
        # 少写 language 时按标题判定；写错了也不许强行改成另一种语言。
        weak = parse_candidates_payload(_payload(items=[
            {"title": "基于CRISPR的基因编辑技术研究", "doi": EN_DOI},
        ]))
        self.assertEqual(weak["items"][0]["language"], "zh")

    def test_truncated_and_placeholder_dois_are_dropped_not_repaired(self):
        for bad in ("10.1371/journal", "10.1146/annurev-biochem-", "not-a-doi"):
            with self.subTest(bad=bad):
                parsed = parse_candidates_payload(_payload(items=[
                    {"doi": bad, "title": "A paper whose DOI was cut by a line break",
                     "authors": ["Jane Smith"], "year": 2019},
                ]))
                self.assertEqual(parsed["total"], 1, "条目本身不该被扔掉")
                self.assertIsNone(parsed["items"][0]["doi"])
                self.assertEqual(parsed["items"][0]["work_key"][:3], "fp:")
                self.assertEqual([entry["reason"] for entry in parsed["skipped"]],
                                 ["E_DOI_DROPPED"])

    def test_a_javascript_landing_url_is_dropped_at_the_border(self):
        parsed = parse_candidates_payload(_payload(items=[
            {"title": "Legit title", "doi": EN_DOI,
             "landing_url": "javascript:alert(document.cookie)"},
            {"title": "Also legit", "doi": "10.1000/xyz123",
             "landing_url": "data:text/html;base64,PHNjcmlwdD4="},
            {"title": "Only a title and a hostile url",
             "landing_url": "javascript:void(0)"},
        ]))
        self.assertEqual(parsed["total"], 3)
        self.assertEqual(parsed["items"][0]["landing_url"],
                         "https://doi.org/" + EN_DOI, "缺省回落到 DOI 落地页")
        self.assertEqual(parsed["items"][1]["landing_url"],
                         "https://doi.org/10.1000/xyz123")
        self.assertIsNone(parsed["items"][2]["landing_url"],
                          "没有 DOI 的条目不该编一个落地页")
        for item in parsed["items"]:
            url = item["landing_url"] or ""
            with self.subTest(work_key=item["work_key"]):
                self.assertFalse(url.startswith(("javascript:", "data:", "file:")))

    def test_an_item_without_any_identity_is_skipped(self):
        parsed = parse_candidates_payload(_payload(items=[
            {"year": 2020, "journal": "Nowhere"},
            {"title": "Only a title survives", "year": 2020},
        ]))
        self.assertEqual(parsed["total"], 1)
        self.assertEqual([entry["reason"] for entry in parsed["skipped"]],
                         ["E_NO_IDENTITY"])
        self.assertEqual(parsed["items"][0]["work_key"][:3], "fp:")

    def test_duplicates_by_work_key_collapse_first_wins(self):
        parsed = parse_candidates_payload(_payload(items=[
            {"title": "First copy", "doi": EN_DOI.upper(), "year": 2020},
            {"title": "Second copy", "doi": EN_DOI, "year": 2020},
            {"title": "基于CRISPR的基因编辑技术研究",
             "external_ids": {"cnki_id": "CNKI20240301"}},
            {"title": "同名同号", "external_ids": {"cnki_id": "CNKI20240301"}},
        ]))
        self.assertEqual(parsed["total"], 2)
        self.assertEqual(parsed["items"][0]["title"], "First copy",
                         "重复条目必须保留第一条")
        reasons = [entry["reason"] for entry in parsed["skipped"]]
        self.assertEqual(reasons, ["E_DUPLICATE", "E_DUPLICATE"])

    def test_a_bad_schema_is_refused_whole(self):
        with self.assertRaises(CandidateError) as caught:
            parse_candidates_payload({"schema": "lm.candidates.v2", "items": []})
        self.assertEqual(caught.exception.code, "E_CANDIDATES_SCHEMA")

    def test_items_must_be_a_list(self):
        with self.assertRaises(CandidateError) as caught:
            parse_candidates_payload({"schema": CANDIDATES_SCHEMA, "items": {}})
        self.assertEqual(caught.exception.code, "E_CANDIDATES_ITEMS")

    def test_years_outside_the_window_are_dropped(self):
        parsed = parse_candidates_payload(_payload(items=[
            {"title": "Too old", "doi": "10.1000/old1", "year": 1202},
            {"title": "Too new", "doi": "10.1000/new1", "year": 20244},
            {"title": "Not a year", "doi": "10.1000/nan1", "year": "2024a"},
            {"title": "Numeric string is fine", "doi": "10.1000/ok1", "year": "2024"},
        ]))
        self.assertEqual([item["year"] for item in parsed["items"]],
                         [None, None, None, 2024])

    def test_authors_accept_both_a_list_and_a_joined_string(self):
        parsed = parse_candidates_payload(_payload(items=[
            {"title": "A", "doi": "10.1000/a1", "authors": ["Jane Smith", "Wei Zhang"]},
            {"title": "B", "doi": "10.1000/b1", "authors": "Jane Smith; Wei Zhang"},
            {"title": "C", "doi": "10.1000/c1", "author": "王小明，赵六"},
        ]))
        self.assertEqual([item["authors"] for item in parsed["items"]], [
            ["Jane Smith", "Wei Zhang"],
            ["Jane Smith", "Wei Zhang"],
            ["王小明", "赵六"],
        ])

    def test_the_first_author_family_is_derived_for_both_scripts(self):
        parsed = parse_candidates_payload(_payload(items=[
            {"title": "A", "doi": "10.1000/a2", "authors": ["Smith, Jane"]},
            {"title": "B", "doi": "10.1000/b2", "authors": ["张三", "李四"]},
        ]))
        self.assertEqual(parsed["items"][0]["first_author_family"], "Smith")
        self.assertEqual(parsed["items"][1]["first_author_family"], "张三",
                         "CJK 作者必须保留全名，不能被当成 '姓, 名' 切开")

    def test_a_file_with_a_bom_still_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_json(Path(tmp) / "candidates.json", _payload(), bom=True)
            parsed = load_candidates_file(path)
        self.assertEqual(parsed["total"], 3)

    def test_a_file_that_is_not_json_reports_a_stable_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "broken.json"
            path.write_text("{ this is not json", encoding="utf-8")
            with self.assertRaises(CandidateError) as caught:
                load_candidates_file(path)
        self.assertEqual(caught.exception.code, "E_CANDIDATES_JSON")

    def test_a_missing_file_reports_a_stable_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(CandidateError) as caught:
                load_candidates_file(Path(tmp) / "absent.json")
        self.assertEqual(caught.exception.code, "E_CANDIDATES_FILE")

    def test_records_are_what_the_discover_page_already_renders(self):
        records = to_bib_records(parse_candidates_payload(_payload()))
        self.assertEqual(len(records), 3)
        first = records[0]
        self.assertEqual(first["doi"], EN_DOI)
        self.assertEqual(first["confirmation_status"], "confirmed")
        self.assertEqual(first["tier"], "DIRECT")
        self.assertEqual(first["discovery_source"], DISCOVERY_SOURCE)
        self.assertEqual(first["work_key"], EN_DOI)
        self.assertEqual(first["authors"], ["Jane Smith", "Wei Zhang"])
        self.assertIn("abstract", first)
        self.assertEqual(records[1]["external_ids"], {"cnki_id": "CNKI20240301"})


class CandidateDiscovery(unittest.TestCase):
    """``find_latest_candidates`` 只认自己的 schema，不认随便一个 json。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.staging = self.root / STAGING_DISCOVERY_DIRNAME

    def test_an_absent_staging_dir_is_not_an_error(self):
        self.assertIsNone(find_latest_candidates(self.root))

    def test_the_documented_filename_wins(self):
        self.staging.mkdir(parents=True)
        _write_json(self.staging / DEFAULT_CANDIDATES_FILENAME, _payload())
        _write_json(self.staging / "another.json", _payload())
        self.assertEqual(find_latest_candidates(self.root),
                         self.staging / DEFAULT_CANDIDATES_FILENAME)

    def test_a_random_json_is_never_picked_up(self):
        self.staging.mkdir(parents=True)
        _write_json(self.staging / "unrelated.json", {"hello": "world"})
        self.assertIsNone(find_latest_candidates(self.root))

    def test_the_newest_valid_payload_wins(self):
        self.staging.mkdir(parents=True)
        older = _write_json(self.staging / "older.json", _payload())
        newer = _write_json(self.staging / "newer.json", _payload())
        os.utime(older, (1, 1))
        os.utime(newer, (2, 2))
        self.assertEqual(find_latest_candidates(self.root), newer)
        self.assertEqual(newer.name, "newer.json")


# --------------------------------------------------------------------------- #
# 3. 导入：只写元数据，但清单导出要能立刻用
# --------------------------------------------------------------------------- #
class ImportIntoDatabase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.library = self.base / "lib"
        self.library.mkdir()
        self.db = Database(self.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.library))
        self.source = _write_json(self.base / "candidates.json", _payload())

    def _works(self):
        rows = self.db._conn.execute(
            "SELECT * FROM works ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def test_every_candidate_becomes_one_work(self):
        result = import_candidates_into_db(self.db, self.source, "lib-a")
        self.assertTrue(result["ok"])
        self.assertEqual(result["imported"], 3)
        self.assertEqual(result["with_doi"], 1)
        self.assertEqual(result["without_doi"], 2)
        self.assertEqual(result["zh_count"], 2)
        self.assertEqual(result["en_count"], 1)
        self.assertEqual(result["schema"], CANDIDATES_SCHEMA)
        self.assertEqual(len(result["work_ids"]), 3)
        self.assertEqual(len(self._works()), 3, "一个候选一行 works，不多不少")

    def test_chinese_metadata_survives_the_round_trip(self):
        import_candidates_into_db(self.db, self.source, "lib-a")
        row = self.db.get_work_by_key(CN_KEY)
        self.assertIsNotNone(row)
        self.assertEqual(row["title"], "基于CRISPR的基因编辑技术研究")
        self.assertEqual(row["abstract"], "综述了 CRISPR 在作物改良中的应用。")
        self.assertEqual(row["language"], "zh")
        self.assertEqual(json.loads(row["external_ids_json"]),
                         {"cnki_id": "CNKI20240301"})
        bib = json.loads(row["bib_json"])
        self.assertEqual(bib["journal"], "中国农业科学")
        self.assertEqual(bib["discovery_source"], DISCOVERY_SOURCE)
        self.assertEqual(bib["authors"], ["张三", "李四"])
        self.assertEqual(bib["landing_url"],
                         "https://kns.cnki.net/kcms/detail/CNKI20240301.html")

    def test_the_english_doi_row_keeps_its_language_and_abstract(self):
        import_candidates_into_db(self.db, self.source, "lib-a")
        row = self.db.get_work_by_key(EN_DOI)
        self.assertEqual(row["language"], "en")
        self.assertIn("genome-wide screen", row["abstract"])
        self.assertEqual(json.loads(row["external_ids_json"]), {})
        bib = json.loads(row["bib_json"])
        self.assertEqual(bib["landing_url"], "https://doi.org/" + EN_DOI)
        self.assertEqual(bib["notes"], "OpenAlex W123456")

    def test_a_job_and_its_items_are_created(self):
        result = import_candidates_into_db(self.db, self.source, "lib-a")
        job_id = result["job_id"]
        self.assertIsNotNone(job_id)
        job = self.db._conn.execute(
            "SELECT library_id, kind, stage, state FROM jobs WHERE id = ?",
            (job_id,)).fetchone()
        self.assertEqual(tuple(job), ("lib-a", "CANDIDATE_IMPORT", "QUEUED", "PENDING"))
        keys = [row["doi_key"] for row in self.db._conn.execute(
            "SELECT doi_key FROM job_items WHERE job_id = ? ORDER BY id",
            (job_id,)).fetchall()]
        self.assertEqual(keys, [EN_DOI, CN_KEY, CSTR_KEY])

    def test_no_job_is_created_when_asked_for_none(self):
        result = import_candidates_into_db(self.db, self.source, "lib-a",
                                           create_job=False)
        self.assertIsNone(result["job_id"])
        self.assertEqual(len(self._works()), 3, "只建作业是可选项，元数据照写")
        self.assertEqual(self.db._conn.execute(
            "SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_a_missing_library_is_refused_before_anything_is_written(self):
        with self.assertRaises(CandidateError) as caught:
            import_candidates_into_db(self.db, self.source, "nope")
        self.assertEqual(caught.exception.code, "E_LIBRARY_MISSING")
        self.assertEqual(len(self._works()), 0)

    def test_reimporting_the_same_file_adds_no_work_row(self):
        import_candidates_into_db(self.db, self.source, "lib-a", create_job=False)
        again = import_candidates_into_db(self.db, self.source, "lib-a",
                                          create_job=False)
        self.assertEqual(again["imported"], 3)
        self.assertEqual(len(self._works()), 3,
                         "同一篇重复导入不得多出一行 works")

    def test_the_unresolved_manifest_carries_both_scripts_immediately(self):
        result = import_candidates_into_db(self.db, self.source, "lib-a")
        manifest_path = self.base / "unresolved.json"
        exported = export_unresolved_manifest(self.db, result["job_id"], manifest_path)
        self.assertEqual(exported["unresolved_count"], 3)

        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["total_items"], 3)
        by_key = {item["work_key"]: item for item in payload["items"]}
        self.assertEqual(set(by_key), {EN_DOI, CN_KEY, CSTR_KEY})

        english = by_key[EN_DOI]
        self.assertEqual(english["doi"], EN_DOI)
        self.assertEqual(english["suggested_filename"],
                         EN_DOI.replace("/", "__") + ".pdf")

        chinese = by_key[CN_KEY]
        self.assertIsNone(chinese["doi"], "非 DOI 条目在清单里 doi 必须是 null")
        self.assertEqual(chinese["external_ids"], {"cnki_id": "CNKI20240301"})
        self.assertEqual(chinese["suggested_filename"], work_key_filename(CN_KEY))
        self.assertEqual(chinese["publisher_hint"], "cnki")
        self.assertEqual(chinese["title"], "基于CRISPR的基因编辑技术研究")
        self.assertEqual(chinese["first_author_family"], "张三")

        cstr_item = by_key[CSTR_KEY]
        self.assertEqual(cstr_item["publisher_hint"], "chinaxiv")
        self.assertEqual(cstr_item["suggested_filename"], work_key_filename(CSTR_KEY))

    def test_an_inline_payload_is_accepted_too(self):
        result = import_candidates_into_db(self.db, _payload(), "lib-a")
        self.assertEqual(result["imported"], 3)
        self.assertEqual(len(self._works()), 3)

    def test_an_already_parsed_payload_is_not_reparsed(self):
        parsed = parse_candidates_payload(_payload())
        result = import_candidates_into_db(self.db, parsed, "lib-a")
        self.assertEqual(result["imported"], 3)
        self.assertEqual(result["skipped"], 0)


# --------------------------------------------------------------------------- #
# 4. CLI 端到端
# --------------------------------------------------------------------------- #
class ImportCandidatesCli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.library = self.base / "lib"
        self.library.mkdir()
        self.staging = self.root / STAGING_DISCOVERY_DIRNAME
        self.staging.mkdir(parents=True)
        self.source = _write_json(self.staging / DEFAULT_CANDIDATES_FILENAME, _payload())
        db = Database(self.root)
        db.register_library("lib-a", "A", str(self.library))
        db.close()

    def invoke(self, argv):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(list(argv))
        return code, json.loads(stream.getvalue())

    def test_a_json_import_reports_the_whole_batch(self):
        code, payload = self.invoke([
            "import-candidates", str(self.source),
            "--portable-root", str(self.root), "--library", "lib-a", "--json",
        ])
        self.assertEqual(code, cli.EXIT_OK, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["imported"], 3)
        self.assertEqual(payload["with_doi"], 1)
        self.assertEqual(payload["without_doi"], 2)
        self.assertEqual(payload["zh_count"], 2)
        self.assertEqual(payload["skipped"], 0)
        self.assertEqual(payload["library_id"], "lib-a")
        self.assertIsNotNone(payload["job_id"])
        self.assertEqual(Path(payload["path"]), self.source)
        self.assertNotIn("records", payload, "--json 不该把 records 塞进输出")

    def test_the_file_can_be_auto_detected(self):
        code, payload = self.invoke([
            "import-candidates", "--portable-root", str(self.root),
            "--library", "lib-a", "--json",
        ])
        self.assertEqual(code, cli.EXIT_OK, payload)
        self.assertEqual(Path(payload["path"]), self.source)
        self.assertEqual(payload["imported"], 3)

    def test_no_job_keeps_the_cli_metadata_only(self):
        code, payload = self.invoke([
            "import-candidates", str(self.source), "--portable-root", str(self.root),
            "--library", "lib-a", "--no-job", "--json",
        ])
        self.assertEqual(code, cli.EXIT_OK, payload)
        self.assertIsNone(payload["job_id"])
        db = Database(self.root)
        self.addCleanup(db.close)
        self.assertEqual(db._conn.execute(
            "SELECT count(*) FROM works").fetchone()[0], 3)
        self.assertEqual(db._conn.execute(
            "SELECT count(*) FROM jobs").fetchone()[0], 0)

    def test_a_missing_file_reports_a_stable_code(self):
        code, payload = self.invoke([
            "import-candidates", str(self.base / "absent.json"),
            "--portable-root", str(self.root), "--library", "lib-a", "--json",
        ])
        self.assertEqual(code, cli.EXIT_INVALID)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "E_CANDIDATES_FILE")

    def test_an_empty_staging_dir_reports_a_stable_code(self):
        self.source.unlink()
        code, payload = self.invoke([
            "import-candidates", "--portable-root", str(self.root),
            "--library", "lib-a", "--json",
        ])
        self.assertEqual(code, cli.EXIT_INVALID)
        self.assertEqual(payload["error"], "E_CANDIDATES_FILE")

    def test_a_bad_schema_reports_a_stable_code(self):
        _write_json(self.source, {"schema": "lm.candidates.v9", "items": []})
        code, payload = self.invoke([
            "import-candidates", str(self.source), "--portable-root", str(self.root),
            "--library", "lib-a", "--json",
        ])
        self.assertEqual(code, cli.EXIT_INVALID)
        self.assertEqual(payload["error"], "E_CANDIDATES_SCHEMA")

    def test_an_unknown_library_reports_a_stable_code(self):
        code, payload = self.invoke([
            "import-candidates", str(self.source), "--portable-root", str(self.root),
            "--library", "ghost", "--json",
        ])
        self.assertEqual(code, cli.EXIT_INVALID)
        self.assertEqual(payload["error"], "E_LIBRARY_MISSING")

    def test_the_human_readable_mode_prints_the_records(self):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main([
                "import-candidates", str(self.source), "--portable-root",
                str(self.root), "--library", "lib-a",
            ])
        self.assertEqual(code, cli.EXIT_OK)
        text = stream.getvalue()
        self.assertIn("imported: 3", text)
        self.assertIn("records:", text, "非 json 模式必须能看到解析出的条目")


# --------------------------------------------------------------------------- #
# 5/6. HTTP 两条路由
# --------------------------------------------------------------------------- #
def _app_key(name: str):
    from litman.server import app as app_module  # noqa: PLC0415

    return getattr(app_module, name.upper())


class _HttpSandbox(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.web = self.base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text(
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '</head><body><div id="root"></div></body></html>', encoding="utf-8")
        self.library = self.base / "lib"
        self.library.mkdir()
        init_portable_root(self.root)
        self.staging = self.root / STAGING_DISCOVERY_DIRNAME
        db = Database(self.root)
        db.register_library("lib-a", "A", str(self.library))
        db.close()

    async def _serve(self):
        app = create_app(self.root, self.web)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        guard = app[_app_key("guard")]
        guard.bind(client.server.port)
        self.headers = {"X-Litman-Token": guard.token}
        return app, client

    def _db(self) -> Database:
        database = Database(self.root)
        self.addCleanup(database.close)
        return database


class DiscoveryCandidatesOverHttp(_HttpSandbox):
    async def test_no_file_is_a_normal_empty_state(self):
        _app, client = await self._serve()
        response = await client.get("/api/discovery/candidates", headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["found"], "没有清单是正常状态，不是错误")
        self.assertEqual(payload["items"], [])
        self.assertIsNone(payload["summary"])
        self.assertEqual(Path(payload["staging_dir"]), self.staging)

    async def test_a_found_file_returns_the_summary_and_the_records(self):
        self.staging.mkdir(parents=True, exist_ok=True)
        source = _write_json(self.staging / DEFAULT_CANDIDATES_FILENAME, _payload())
        _app, client = await self._serve()
        response = await client.get("/api/discovery/candidates", headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["found"])
        self.assertEqual(Path(payload["path"]), source)
        summary = payload["summary"]
        self.assertEqual(summary["total"], 3)
        self.assertEqual(summary["zh_count"], 2)
        self.assertEqual(summary["en_count"], 1)
        self.assertEqual(summary["with_doi"], 1)
        self.assertEqual(summary["skipped"], 0)
        self.assertEqual(len(payload["items"]), 3)
        self.assertEqual(payload["items"][1]["work_key"], CN_KEY)
        self.assertEqual(payload["records"][0]["doi"], EN_DOI)
        self.assertEqual(payload["records"][0]["discovery_source"], DISCOVERY_SOURCE)

    async def test_an_explicit_path_can_be_inspected(self):
        self.staging.mkdir(parents=True, exist_ok=True)
        elsewhere = _write_json(self.base / "handed" / "mine.json", _payload())
        _app, client = await self._serve()
        response = await client.get(
            "/api/discovery/candidates",
            params={"path": str(elsewhere)}, headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["found"])
        self.assertEqual(Path(payload["path"]), elsewhere)

    async def test_a_broken_file_is_a_400_with_the_code(self):
        self.staging.mkdir(parents=True, exist_ok=True)
        bad = _write_json(self.staging / "bad.json",
                          {"schema": "lm.candidates.v9", "items": []})
        _app, client = await self._serve()
        response = await client.get("/api/discovery/candidates",
                                   params={"path": str(bad)}, headers=self.headers)
        self.assertEqual(response.status, 400)
        payload = await response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"], "E_CANDIDATES_SCHEMA")


class ImportCandidatesOverHttp(_HttpSandbox):
    async def test_a_path_import_lands_works_and_a_job(self):
        self.staging.mkdir(parents=True, exist_ok=True)
        source = _write_json(self.staging / DEFAULT_CANDIDATES_FILENAME, _payload())
        _app, client = await self._serve()
        response = await client.post(
            "/api/discovery/import-candidates",
            json={"library_id": "lib-a", "path": str(source)}, headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["imported"], 3)
        self.assertEqual(len(payload["work_ids"]), 3)
        self.assertIsNotNone(payload["job_id"])

        db = self._db()
        self.assertEqual(db._conn.execute(
            "SELECT count(*) FROM works").fetchone()[0], 3)
        self.assertIsNotNone(db.get_work_by_key(CN_KEY))
        job = db._conn.execute("SELECT kind, library_id FROM jobs WHERE id = ?",
                               (payload["job_id"],)).fetchone()
        self.assertEqual(tuple(job), ("CANDIDATE_IMPORT", "lib-a"))

    async def test_the_latest_file_is_used_when_no_path_is_given(self):
        self.staging.mkdir(parents=True, exist_ok=True)
        _write_json(self.staging / DEFAULT_CANDIDATES_FILENAME, _payload())
        _app, client = await self._serve()
        response = await client.post(
            "/api/discovery/import-candidates",
            json={"library_id": "lib-a"}, headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["imported"], 3)

    async def test_an_inline_payload_works_without_any_file(self):
        _app, client = await self._serve()
        response = await client.post(
            "/api/discovery/import-candidates",
            json={"library_id": "lib-a", "payload": _payload(),
                  "create_job": False}, headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["imported"], 3)
        self.assertIsNone(payload["job_id"], "create_job=false 不该建作业")
        db = self._db()
        self.assertEqual(db._conn.execute(
            "SELECT count(*) FROM works").fetchone()[0], 3)

    async def test_a_missing_library_id_is_rejected_before_the_db_is_touched(self):
        self.staging.mkdir(parents=True, exist_ok=True)
        _write_json(self.staging / DEFAULT_CANDIDATES_FILENAME, _payload())
        _app, client = await self._serve()
        response = await client.post("/api/discovery/import-candidates",
                                     json={}, headers=self.headers)
        self.assertEqual(response.status, 400)
        payload = await response.json()
        self.assertEqual(payload["error"], "E_LIBRARY_MISSING")
        db = self._db()
        self.assertEqual(db._conn.execute(
            "SELECT count(*) FROM works").fetchone()[0], 0)

    async def test_an_absent_file_is_a_400(self):
        _app, client = await self._serve()
        response = await client.post("/api/discovery/import-candidates",
                                     json={"library_id": "lib-a"},
                                     headers=self.headers)
        self.assertEqual(response.status, 400)
        payload = await response.json()
        self.assertEqual(payload["error"], "E_CANDIDATES_FILE")

    async def test_an_unknown_library_is_a_400(self):
        self.staging.mkdir(parents=True, exist_ok=True)
        _write_json(self.staging / DEFAULT_CANDIDATES_FILENAME, _payload())
        _app, client = await self._serve()
        response = await client.post(
            "/api/discovery/import-candidates",
            json={"library_id": "ghost", "path":
                  str(self.staging / DEFAULT_CANDIDATES_FILENAME)},
            headers=self.headers)
        self.assertEqual(response.status, 400)
        payload = await response.json()
        self.assertEqual(payload["error"], "E_LIBRARY_MISSING")

    async def test_a_bad_schema_is_a_400(self):
        self.staging.mkdir(parents=True, exist_ok=True)
        bad = _write_json(self.staging / "bad.json",
                          {"schema": "lm.candidates.v9", "items": []})
        _app, client = await self._serve()
        response = await client.post(
            "/api/discovery/import-candidates",
            json={"library_id": "lib-a", "path": str(bad)}, headers=self.headers)
        self.assertEqual(response.status, 400)
        payload = await response.json()
        self.assertEqual(payload["error"], "E_CANDIDATES_SCHEMA")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
