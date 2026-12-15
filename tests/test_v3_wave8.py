"""V3.1 Wave 8 验收：DOI 作者名防护、网格自适应、设置页布局、GROBID 静默自启。

守五件事：

1. **DOI 不是人名**：SICI 时代的文件名（``10.1666_0094-8373(2003)029_0468_...``）
   会被 ``Author (Year) Title`` 规则误读成作者，进而在库里建出一个 ``10/`` 目录。
   这是 ADR-0002（绝不编造作者）的直接推论，必须在解析与命名两层同时拦住；
2. **界面栅格不再裁切**：``justify-content: center`` 在 flex 负溢出时会把顶部内容
   推到滚动区域之外，工具栏展开后按钮永远够不着——改用 ``safe center``，并让
   工具栏卡片自适应高度，把下面的表往下推；
3. **设置页是整齐的 2×2**：``auto-fit + 340px`` 在宽屏会铺出 3–5 列，四张卡只占
   一半宽度；Agent 引擎是长表单，必须独占一整行；
4. **GROBID 只连回环**：地址里的远程主机、内嵌账号密码一律拒绝；
5. **静默自启**：不弹黑窗、不用 ``shell=True``、日志进 ``logs/grobid.log``、
   重复点击不会拉起第二个 JVM。全部离线：进程与探针都是替身。
"""

from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))
from tests.ui_source import read_page_source  # noqa: E402

from tests.style_source import read_stylesheet  # noqa: E402

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

from litman.adoption.extract import (  # noqa: E402
    _clean_author_prefix,
    _is_doi_like_stem,
    parse_filename_identity,
)
from litman.archive import naming as naming_mod  # noqa: E402
from litman.archive.naming import (  # noqa: E402
    NamingError,
    classify_directory,
    is_valid_author_name,
    resolve_author,
)
from litman.archive.planner import plan_organize  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import (  # noqa: E402
    DEFAULT_GROBID_AUTO_START,
    DEFAULT_GROBID_BASE,
    DEFAULT_GROBID_LAUNCH_CMD,
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
    normalize_grobid_base,
    save_config,
)
from litman.server.app import create_app  # noqa: E402
from litman.server.auth import AccessGuard  # noqa: E402
from litman.server.grobid_manager import (  # noqa: E402
    LOG_NAME,
    STARTUP_GRACE_SECONDS,
    GrobidManager,
    GrobidStartError,
    _argv_for,
)
from litman.validation.pdf_tech import sha256_of  # noqa: E402

TOKEN_HEADER = "X-Litman-Token"

#: 真实世界里出现过的两个文件名（Wiley / ESA 的 SICI 命名）。
SICI_DOI_STEMS = (
    "10.1666_0094-8373(2003)029_0468_clofrt_2.0.co;2",
    "10.1890_1051-0761(1998)008[0891_affuss]2.0.co;2",
)


class _Target:
    """``resolve_author`` / ``build_name`` 只需要这三个字段。"""

    kind = "ARTICLE"

    def __init__(self, author=None, *, title="A paper", doi="10.1234/x", year=2020):
        self.first_author_family = author
        self.title = title
        self.doi = doi
        self.year = year


# --------------------------------------------------------------------------- #
# Part 1: 文件名里的 DOI 不再被当成作者
# --------------------------------------------------------------------------- #


class DoiStemTests(unittest.TestCase):
    def test_sici_stems_are_recognised_as_dois(self):
        for stem in SICI_DOI_STEMS:
            self.assertTrue(_is_doi_like_stem(stem), stem)

    def test_prefixed_forms_are_recognised(self):
        for stem in ("doi:10.1234/abc", "DOI 10.1234/abc", "10.1234_abc",
                     "10.12345/xyz", "10.1002-app" ):
            self.assertTrue(_is_doi_like_stem(stem), stem)

    def test_ordinary_names_are_not_dois(self):
        for stem in ("Smith (2001) A title", "Zhang 2001 Something",
                     "10 things I hate about reviews", "Smith - 2001 - Title"):
            self.assertFalse(_is_doi_like_stem(stem), stem)

    def test_sici_filenames_are_never_parsed_as_author_year_title(self):
        for stem in SICI_DOI_STEMS:
            parsed = parse_filename_identity(stem)
            self.assertFalse(parsed["matched"], parsed)
            self.assertIsNone(parsed["first_author_family"], parsed)
            self.assertIsNone(parsed["year"], parsed)

    def test_doi_prefixed_stem_is_not_parsed(self):
        parsed = parse_filename_identity("doi:10.1234_abc(2001)Title")
        self.assertFalse(parsed["matched"])

    def test_normal_patterns_still_match(self):
        parsed = parse_filename_identity("Smith (2001) A title of the paper")
        self.assertTrue(parsed["matched"])
        self.assertEqual(parsed["first_author_family"], "Smith")
        self.assertEqual(parsed["year"], 2001)

        spaced = parse_filename_identity("Zhang - 1999 - Another title")
        self.assertTrue(spaced["matched"])
        self.assertEqual(spaced["first_author_family"], "Zhang")

        # 只有年份、没有作者：可以解析出年份与标题，但绝不凭空造一个作者。
        year_first = parse_filename_identity("2003 - A title without an author")
        self.assertTrue(year_first["matched"])
        self.assertIsNone(year_first["first_author_family"])


class CleanAuthorPrefixTests(unittest.TestCase):
    def test_identifiers_are_rejected(self):
        for raw in ("029_0468_clofrt_2.0.co;2", "10.1666/0094-8373",
                    "Zhang_2001", "a/b", "a\\b", "[0891_affuss]",
                    "http://example.org/x", "doi:10.1234/x", "arXiv:1234.5678",
                    "12345"):
            self.assertIsNone(_clean_author_prefix(raw), raw)

    def test_real_family_names_survive(self):
        for raw, expected in (
            ("Jean-Luc", "Jean-Luc"),
            ("O'Brien", "O'Brien"),
            ("van der Berg", "van der Berg"),
            ("Müller", "Müller"),
            ("García", "García"),
            ("张三", "张三"),
            ("Smith J.", "Smith"),
        ):
            self.assertEqual(_clean_author_prefix(raw), expected, raw)


class IsValidAuthorTests(unittest.TestCase):
    def test_rejects_empty_and_identifiers(self):
        for value in ("", "   ", "10.1666/abc", "10.1890_1051", "12345",
                      "a_b", "a/b", "a\\b", "[x]", "http://x", "https://x"):
            self.assertFalse(is_valid_author_name(value), value)

    def test_accepts_real_names(self):
        for value in ("Zhang", "Jean-Luc", "O'Brien", "van der Berg",
                      "Müller", "García", "张三", "Smith J.", "de la Cruz"):
            self.assertTrue(is_valid_author_name(value), value)


class ResolveAuthorTests(unittest.TestCase):
    def test_valid_author_wins(self):
        self.assertEqual(resolve_author(_Target("Zhang")), "Zhang")

    def test_invalid_author_falls_through_to_editor(self):
        self.assertEqual(resolve_author(_Target("10.1666/x"), editor="Smith"), "Smith")

    def test_invalid_author_falls_through_to_institution(self):
        self.assertEqual(
            resolve_author(_Target("029_0468"), institution="Academy of Sciences"),
            "Academy of Sciences")

    def test_invalid_author_alone_raises_invalid_not_missing(self):
        with self.assertRaises(NamingError) as caught:
            resolve_author(_Target("10.1666_0094-8373(2003)029"))
        self.assertEqual(caught.exception.code, "E_AUTHOR_INVALID")

    def test_all_empty_still_raises_missing(self):
        for target in (_Target(None), _Target(""), _Target("   ")):
            with self.assertRaises(NamingError) as caught:
                resolve_author(target)
            self.assertEqual(caught.exception.code, "E_AUTHOR_MISSING")

    def test_editor_is_never_invented_when_blank(self):
        with self.assertRaises(NamingError) as caught:
            resolve_author(_Target(None), editor="   ", institution="")
        self.assertEqual(caught.exception.code, "E_AUTHOR_MISSING")


class ClassifyDirectoryTests(unittest.TestCase):
    def test_valid_names(self):
        self.assertEqual(classify_directory("Zhang"), "Zh")
        self.assertEqual(classify_directory("O'Brien"), "OB")
        # V3.2-W15：中文姓氏按**读音**归目录，``张三`` 与 ``Zhang`` 同一个 ``Zh/``。
        # 这条断言在 Wave 8 时是 ``"张三"``（当时直接把两个字当目录名），Wave 15
        # 把它改成了拼音分桶——这是本波要替换的旧契约，不是回归。
        self.assertEqual(classify_directory("张三"), "Zh")

    def test_empty_is_still_missing(self):
        with self.assertRaises(NamingError) as caught:
            classify_directory("")
        self.assertEqual(caught.exception.code, "E_AUTHOR_MISSING")

    def test_identifier_is_invalid(self):
        with self.assertRaises(NamingError) as caught:
            classify_directory("10.1666_0094")
        self.assertEqual(caught.exception.code, "E_AUTHOR_INVALID")

    def test_build_name_refuses_a_doi_author(self):
        with self.assertRaises(NamingError) as caught:
            naming_mod.build_name(_Target("10.1666_0094-8373(2003)029"))
        self.assertEqual(caught.exception.code, "E_AUTHOR_INVALID")

    def test_build_name_still_works_for_people(self):
        naming = naming_mod.build_name(_Target("Zhang"), template=None)
        self.assertEqual(naming.directory, "Zh")
        self.assertTrue(naming.filename.startswith("Zhang - 2020 - "))


class PlanOrganizeReviewTests(unittest.TestCase):
    """``plan_organize`` 必须把它放进 review_required，而不是建一个 ``10/`` 目录。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.paths = init_portable_root(self.base / "portable")
        self.lib = self.base / "lib-a"
        self.lib.mkdir()
        self.db = Database(self.paths.root)
        self.db.register_library("lib-a", "A", str(self.lib))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def _register(self, name: str, author: str, doi: str) -> Path:
        path = self.lib / name
        path.write_bytes(b"%PDF-1.4 registry fixture")
        work = self.db.upsert_work(doi=doi, title="A title", first_author_family=author,
                                   year=2003)
        file_id = self.db.upsert_file(library_id="lib-a", rel_path=name,
                                      size_bytes=path.stat().st_size, sha256=sha256_of(path))
        self.db.link_work_file(work, file_id, "lib-a", is_primary=True)
        return path

    def test_doi_like_author_goes_to_review_and_creates_no_digit_folder(self):
        self._register(SICI_DOI_STEMS[0] + ".pdf", SICI_DOI_STEMS[0],
                       "10.1666/0094-8373(2003)029")
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(plan["actions"], [], "a DOI author must never become an action")
        reasons = [item["reason"] for item in plan["review_required"]]
        self.assertEqual(reasons, ["E_AUTHOR_INVALID"])
        self.assertFalse((self.lib / "10").exists())

    def test_a_real_author_still_produces_an_action(self):
        self._register("loose.pdf", "Zhang", "10.1234/alpha")
        plan = plan_organize(self.db, "lib-a")
        self.assertEqual(len(plan["actions"]), 1)
        target = Path(plan["actions"][0]["target_path"])
        self.assertEqual(target.parent.name, "Zh")
        self.assertTrue(target.name.startswith("Zhang - "))
        self.assertEqual(target.suffix, ".pdf")
        self.assertEqual(plan["review_required"], [])


# --------------------------------------------------------------------------- #
# Part 2 / 3: 界面契约（栅格、设置页、文案）
# --------------------------------------------------------------------------- #


class GridContractTests(unittest.TestCase):
    def setUp(self):
        self.css = read_stylesheet(SOURCE / "ui/src/styles/app.css")
        self.grid = (SOURCE / "ui/src/components/ModuleGrid.tsx").read_text(encoding="utf-8")
        self.library = read_page_source(SOURCE / "ui/src/pages/LibraryPage.tsx")

    def test_tight_cards_use_safe_center(self):
        # plain ``center`` 在 flex 负溢出时会把顶部推出滚动范围。
        rule = re.search(r"\.grid-cell-body > \.card\.tight \{[^}]*\}", self.css)
        self.assertIsNotNone(rule)
        self.assertIn("justify-content: safe center", rule.group(0))

    def test_rows_can_grow(self):
        rule = re.search(r"\.grid-body \{[^}]*\}", self.css)
        self.assertIn("grid-auto-rows: minmax(112px, auto)", rule.group(0))

    def test_normal_cells_keep_the_exact_span_height(self):
        rule = re.search(r"^\.grid-cell \{[^}]*\}", self.css, re.MULTILINE)
        self.assertIn("--row-span", rule.group(0))
        self.assertIn("112px", rule.group(0))
        self.assertIn("16px", rule.group(0))

    def test_auto_height_cell_rules_exist(self):
        for needle in (".grid-cell.is-auto-height {", ".grid-cell.is-auto-height > .grid-cell-body",
                       ".grid-cell.is-auto-height > .grid-cell-body > .card"):
            self.assertIn(needle, self.css)
        block = re.search(r"\.grid-cell\.is-auto-height \{[^}]*\}", self.css).group(0)
        self.assertIn("height: auto", block)

    def test_auto_height_cells_hug_their_content(self):
        """V4.1-W29：这条断言**取代**了旧的 ``min-height: 112px`` 要求。

        旧断言要求自适应单元至少 112px 高，在 Wave 28 之前是正确的：那时自动
        高度只用于"会展开的工具栏"，最小高度是给它的兜底。Wave 29 把它推广到
        收起态的 `CollapsibleBar`（约 40px）与空闲态的 Stage-2 卡之后，112px 的
        下限就变成了**故障本身**：36px 的收起条仍然占 112px，展开成 span 2 时
        更是留下约 200px 的死空白（用户截图里的真实现场）。

        所以这里改钉新的不变量：自适应单元不跨行、不被 stretch 拉满、没有最小
        高度地板——它的高度完全由内容决定。展开态照旧长高把下面的内容往下推，
        那是 `height: auto` 负责的部分，上一条断言仍然守着。
        """
        block = re.search(r"\.grid-cell\.is-auto-height \{[^}]*\}", self.css).group(0)
        self.assertIn("min-height: 0", block)
        self.assertIn("align-self: start", block)
        self.assertIn("grid-row: auto", block)
        # 轨道本身也必须能缩到内容高度，否则 36px 的条仍然占 112px。
        self.assertRegex(
            self.css,
            r"\.grid-body:has\(> \.grid-cell\.is-auto-height\)\s*\{[^}]*grid-auto-rows:\s*auto")
        # 自动高度单元**不跨行**：ModuleGrid 不能再给它写 span。
        self.assertIn('gridRow: autoHeight ? "auto" : `span ${span.h}`', self.grid)

    def test_narrow_container_resets_the_height(self):
        blocks = re.findall(r"@container \(max-width: 860px\) \{[\s\S]*?\n\}", self.css)
        grid_block = next(block for block in blocks if ".grid-cell" in block)
        self.assertIn("height: auto", grid_block)

    def test_module_grid_feeds_the_row_span_and_the_class(self):
        self.assertIn('"--row-span": span.h', self.grid)
        self.assertIn("is-auto-height", self.grid)
        self.assertIn("autoHeight", self.grid)
        self.assertIn("module.autoHeight", self.grid)

    def test_library_toolbar_is_auto_height(self):
        block = re.search(r'id: "toolbar"[\s\S]{0,400}?node:', self.library).group(0)
        self.assertIn("autoHeight: true", block)


class SettingsLayoutContractTests(unittest.TestCase):
    def setUp(self):
        self.css = read_stylesheet(SOURCE / "ui/src/styles/app.css")
        self.shell = (SOURCE / "ui/src/pages/SettingsShell.tsx").read_text(encoding="utf-8")
        self.card = (SOURCE / "ui/src/components/AgentsCard.tsx").read_text(encoding="utf-8")

    def test_grid_is_two_balanced_columns(self):
        rule = re.search(r"\.settings-grid \{[^}]*\}", self.css).group(0)
        self.assertIn("repeat(2, minmax(0, 1fr))", rule)
        self.assertIn("align-items: stretch", rule)

    def test_grid_collapses_at_860(self):
        self.assertIn("@container (max-width: 860px)", self.css)

    def test_general_tab_has_exactly_five_cards_in_the_grid(self):
        # Wave 17 在 GROBID 卡片之前插入了「Zotero 联动」卡片：数量从 4 变 5，
        # 仍然锁死「多一张少一张都要改这条用例」，避免网格里悄悄堆卡片。
        start = self.shell.index('<div className="settings-grid">')
        end = self.shell.index("<AgentsCard")
        region = self.shell[start:end]
        self.assertEqual(region.count('<div className="card">'), 5)
        self.assertIn("界面语言", region)
        self.assertIn("CodeBuddy", region)
        self.assertIn("GROBID", region)
        self.assertIn('t("Zotero 联动")', region)
        self.assertIn('t("终端")', region)

    def test_agents_card_lives_outside_the_grid(self):
        self.assertGreater(self.shell.index("<AgentsCard"), self.shell.index('<div className="settings-grid">'))
        # 网格必须在 AgentsCard 之前闭合：两者之间出现 </div> 收尾的是 .page 之前那层。
        between = self.shell[self.shell.index('<div className="settings-grid">'):self.shell.index("<AgentsCard")]
        self.assertIn("</div>", between)

    def test_agent_rows_are_collapsed_by_default(self):
        self.assertIn("openIds", self.card)
        self.assertIn("const open = openIds.has(agent.id) || dirty || busy", self.card)
        self.assertIn("toggleOpen", self.card)
        self.assertIn('{open ? t("收起") : t("编辑")}', self.card)

    def test_agent_form_is_a_two_column_subgrid(self):
        self.assertIn('className="agent-form-grid"', self.card)
        rule = re.search(r"\.agent-form-grid \{[^}]*\}", self.css).group(0)
        self.assertIn("repeat(2, minmax(0, 1fr))", rule)


class I18nTests(unittest.TestCase):
    def setUp(self):
        self.ui = SOURCE / "ui" / "src"
        self.en = (self.ui / "i18n/en.ts").read_text(encoding="utf-8")
        self.keys = re.findall(r'^\s*"((?:[^"\\]|\\.)*)"\s*:', self.en, re.MULTILINE)

    def test_no_duplicate_keys(self):
        seen = {}
        duplicates = []
        for key in self.keys:
            if key in seen:
                duplicates.append(key)
            seen[key] = True
        self.assertEqual(duplicates, [])

    def test_every_literal_key_has_a_translation(self):
        pattern = re.compile(r"""\bt\(\s*"((?:[^"\\]|\\.)*)"\s*\)""")
        cjk = re.compile(r"[\u4e00-\u9fff]")
        known = set(self.keys)
        missing = []
        for path in sorted(self.ui.rglob("*")):
            if path.suffix not in (".tsx", ".ts") or path.name == "en.ts":
                continue
            if "node_modules" in path.parts:
                continue
            for match in pattern.finditer(path.read_text(encoding="utf-8")):
                key = match.group(1)
                if cjk.search(key) and key not in known:
                    missing.append("%s: %s" % (path.name, key))
        self.assertEqual(sorted(set(missing)), [])

    def test_wave8_strings_are_translated(self):
        for key in ("服务地址", "启动脚本 / 程序路径", "开启 GROBID 时自动启动",
                    "GROBID 未打开：PDF 会退回内置解析器，字段可能不全",
                    "正在后台启动 GROBID…（首次启动要几十秒）",
                    "配置启动途径", "重新检测", "编辑", "收起",
                    "作者名无效（如 DOI 或编号）"):
            self.assertIn('"%s"' % key, self.en, key)


class DiscoverPageContractTests(unittest.TestCase):
    def setUp(self):
        self.page = (SOURCE / "ui/src/pages/DiscoverPage.tsx").read_text(encoding="utf-8")
        self.app = (SOURCE / "ui/src/App.tsx").read_text(encoding="utf-8")

    def test_settings_callback_is_wired(self):
        self.assertIn("onOpenSettings", self.page)
        self.assertIn("onOpenSettings={openSettings}", self.app)

    def test_probes_and_starts_through_the_api(self):
        self.assertIn('"/api/grobid/status"', self.page)
        self.assertIn('"/api/grobid/start"', self.page)

    def test_auto_start_is_guarded_by_a_ref(self):
        self.assertIn("autoStartRef", self.page)
        self.assertIn("if (autoStartRef.current) return;", self.page)

    def test_polling_is_bounded(self):
        self.assertIn("60_000", self.page)
        self.assertIn("window.setInterval", self.page)

    def test_offers_the_three_recovery_actions(self):
        for label in ('t("启动 GROBID")', 't("配置启动途径")', 't("重新检测")'):
            self.assertIn(label, self.page)


# --------------------------------------------------------------------------- #
# Part 4: 配置层
# --------------------------------------------------------------------------- #


class GrobidBaseTests(unittest.TestCase):
    def test_defaults_are_loopback_and_off(self):
        self.assertEqual(DEFAULT_GROBID_BASE, "http://127.0.0.1:8070")
        self.assertEqual(DEFAULT_GROBID_LAUNCH_CMD, "")
        self.assertFalse(DEFAULT_GROBID_AUTO_START)

    def test_empty_falls_back_to_the_default(self):
        for value in (None, "", "   "):
            self.assertEqual(normalize_grobid_base(value), DEFAULT_GROBID_BASE)

    def test_loopback_hosts_are_accepted(self):
        for value in ("http://127.0.0.1:8070", "http://localhost:8070",
                      "https://[::1]:8070", "http://0.0.0.0:8070".replace("0.0.0.0", "127.0.0.1")):
            self.assertTrue(normalize_grobid_base(value).startswith("http"))

    def test_trailing_slash_is_stripped(self):
        self.assertEqual(normalize_grobid_base("http://127.0.0.1:8070/"),
                         "http://127.0.0.1:8070")

    def test_remote_hosts_are_refused(self):
        for value in ("http://192.168.1.5:8070", "http://example.org:8070",
                      "http://10.0.0.9:8070"):
            with self.assertRaises(PortableError) as caught:
                normalize_grobid_base(value)
            self.assertEqual(caught.exception.code, "E_CONFIG_GROBID_BASE")

    def test_credentials_are_refused(self):
        with self.assertRaises(PortableError) as caught:
            normalize_grobid_base("http://user:pass@127.0.0.1:8070")
        self.assertEqual(caught.exception.code, "E_CONFIG_GROBID_BASE")

    def test_bad_scheme_is_refused(self):
        for value in ("127.0.0.1:8070", "ftp://127.0.0.1", "//127.0.0.1"):
            with self.assertRaises(PortableError):
                normalize_grobid_base(value)


class GrobidConfigTests(unittest.TestCase):
    def test_defaults(self):
        config = PortableConfig()
        self.assertEqual(config.grobid_base, DEFAULT_GROBID_BASE)
        self.assertEqual(config.grobid_launch_cmd, "")
        self.assertFalse(config.grobid_auto_start)

    def test_roundtrip(self):
        config = PortableConfig(grobid_base="http://127.0.0.1:8071/",
                                grobid_launch_cmd="  tools\\start-grobid.bat  ",
                                grobid_auto_start=True)
        payload = config.to_dict()
        self.assertEqual(payload["grobid_base"], "http://127.0.0.1:8071")
        self.assertEqual(payload["grobid_launch_cmd"], "tools\\start-grobid.bat")
        self.assertTrue(payload["grobid_auto_start"])
        again = PortableConfig.from_dict(json.loads(json.dumps(payload)))
        self.assertEqual(again.grobid_base, "http://127.0.0.1:8071")
        self.assertTrue(again.grobid_auto_start)

    def test_reading_a_remote_base_falls_back_instead_of_failing(self):
        # 手改坏的 settings.json 不能让程序起不来。
        config = PortableConfig.from_dict({"grobid_base": "http://example.org:8070"})
        self.assertEqual(config.grobid_base, DEFAULT_GROBID_BASE)

    def test_saving_a_remote_base_is_refused(self):
        config = PortableConfig()
        config.grobid_base = "http://example.org:8070"
        with self.assertRaises(PortableError) as caught:
            config.validate()
        self.assertEqual(caught.exception.code, "E_CONFIG_GROBID_BASE")

    def test_truthy_auto_start_is_normalised(self):
        self.assertTrue(PortableConfig(grobid_auto_start="true").grobid_auto_start)
        self.assertFalse(PortableConfig(grobid_auto_start="no").grobid_auto_start)


# --------------------------------------------------------------------------- #
# Part 4: 静默启动状态机
# --------------------------------------------------------------------------- #


class _FakeProc:
    def __init__(self, alive: bool = True) -> None:
        self._alive = alive

    def poll(self):
        return None if self._alive else 0


class GrobidManagerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.calls: list = []

        def starter(argv, *, cwd, log_path):
            self.calls.append({"argv": argv, "cwd": cwd, "log_path": log_path})
            return _FakeProc()

        self.manager = GrobidManager(self.root, starter=starter)
        self.script = self.root / "tools" / "start-grobid.bat"
        self.script.parent.mkdir(parents=True)
        self.script.write_text("@echo off\n", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _config(self, **kwargs) -> PortableConfig:
        base = {"grobid_base": "http://127.0.0.1:8070",
                "grobid_launch_cmd": str(self.script)}
        base.update(kwargs)
        return PortableConfig(**base)

    @staticmethod
    def _offline():
        return {"available": False, "base": "http://127.0.0.1:8070", "detail": ""}

    @staticmethod
    def _online():
        return {"available": True, "base": "http://127.0.0.1:8070", "detail": ""}

    def test_status_shape(self):
        status = self.manager.status(self._config(), self._offline)
        for key in ("available", "base", "detail", "launch_cmd", "launch_configured",
                    "auto_start", "starting", "log_path"):
            self.assertIn(key, status)
        self.assertFalse(status["available"])
        self.assertTrue(status["launch_configured"])
        self.assertFalse(status["starting"])
        self.assertTrue(status["log_path"].endswith(LOG_NAME))

    def test_status_without_a_configured_script(self):
        status = self.manager.status(self._config(grobid_launch_cmd=""), self._offline)
        self.assertFalse(status["launch_configured"])
        self.assertEqual(status["launch_cmd"], "")

    def test_status_survives_a_broken_probe(self):
        def boom():
            raise RuntimeError("probe exploded")

        status = self.manager.status(self._config(), boom)
        self.assertFalse(status["available"])

    def test_start_without_a_command_is_refused(self):
        with self.assertRaises(GrobidStartError) as caught:
            self.manager.start(self._config(grobid_launch_cmd=""), self._offline)
        self.assertEqual(caught.exception.code, "E_GROBID_NO_CMD")
        self.assertEqual(self.calls, [])

    def test_start_with_a_missing_script_is_refused(self):
        missing = self.root / "tools" / "nope.bat"
        with self.assertRaises(GrobidStartError) as caught:
            self.manager.start(self._config(grobid_launch_cmd=str(missing)), self._offline)
        self.assertEqual(caught.exception.code, "E_GROBID_CMD_MISSING")
        self.assertIn("nope.bat", caught.exception.detail)

    def test_start_when_already_alive_does_not_spawn(self):
        result = self.manager.start(self._config(), self._online)
        self.assertTrue(result["already_running"])
        self.assertFalse(result["started"])
        self.assertEqual(self.calls, [])

    def test_start_spawns_through_cmd_for_a_bat_file(self):
        result = self.manager.start(self._config(), self._offline)
        self.assertTrue(result["ok"])
        self.assertTrue(result["started"])
        self.assertTrue(result["starting"])
        self.assertEqual(len(self.calls), 1)
        call = self.calls[0]
        self.assertEqual(call["argv"], ["cmd.exe", "/c", str(self.script.resolve())])
        # 相对路径（start-grobid.bat 里的 ../grobid）只有在脚本目录里才成立。
        self.assertEqual(call["cwd"], str(self.script.resolve().parent))
        self.assertEqual(Path(call["log_path"]), self.root / "logs" / LOG_NAME)

    def test_concurrent_starts_are_deduplicated(self):
        first = self.manager.start(self._config(), self._offline)
        self.assertTrue(first["started"])
        second = self.manager.start(self._config(), self._offline)
        self.assertFalse(second["started"])
        self.assertTrue(second["already_starting"])
        self.assertTrue(second["starting"])
        self.assertEqual(len(self.calls), 1)

    def test_a_dead_process_can_be_restarted(self):
        self.manager.start(self._config(), self._offline)
        self.manager._process = _FakeProc(alive=False)
        again = self.manager.start(self._config(), self._offline)
        self.assertTrue(again["started"])
        self.assertEqual(len(self.calls), 2)

    def test_grace_window_is_bounded(self):
        self.manager.start(self._config(), self._offline)
        self.manager._started_at -= STARTUP_GRACE_SECONDS + 1
        later = self.manager.start(self._config(), self._offline)
        self.assertTrue(later["started"], "after the grace window a new start is allowed")

    def test_relative_paths_resolve_against_the_portable_root(self):
        result = self.manager.start(
            self._config(grobid_launch_cmd="tools\\start-grobid.bat"), self._offline)
        self.assertTrue(result["started"])
        self.assertEqual(self.calls[0]["argv"][-1], str(self.script.resolve()))

    def test_outer_quotes_are_stripped(self):
        result = self.manager.start(
            self._config(grobid_launch_cmd='"%s"' % self.script), self._offline)
        self.assertTrue(result["started"])

    def test_argv_per_script_kind(self):
        self.assertEqual(_argv_for(Path("C:/x/start.bat")), ["cmd.exe", "/c", "C:\\x\\start.bat"])
        self.assertEqual(_argv_for(Path("C:/x/start.cmd")), ["cmd.exe", "/c", "C:\\x\\start.cmd"])
        self.assertEqual(
            _argv_for(Path("C:/x/start.ps1")),
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", "C:\\x\\start.ps1"])
        self.assertEqual(_argv_for(Path("C:/x/grobid.exe")), ["C:\\x\\grobid.exe"])

    def test_auto_start_flag_is_reported(self):
        status = self.manager.status(self._config(grobid_auto_start=True), self._offline)
        self.assertTrue(status["auto_start"])


# --------------------------------------------------------------------------- #
# Part 4: HTTP 端点
# --------------------------------------------------------------------------- #


class _ApiCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.script = self.root / "tools" / "start-grobid.bat"
        self.script.parent.mkdir(parents=True)
        self.script.write_text("@echo off\n", encoding="utf-8")
        self.calls: list = []
        # 探针只回答"在不在"；地址由管理器的 config 兜底（真实探针由 app 绑定）。
        self.probe_result = {"available": False, "detail": ""}
        self.guard = AccessGuard()

    def tearDown(self):
        self._tmp.cleanup()

    def _starter(self, argv, *, cwd, log_path):
        self.calls.append({"argv": argv, "cwd": cwd, "log_path": log_path})
        return _FakeProc()

    async def _start(self, config: PortableConfig) -> None:
        save_config(self.paths, config)

        def probe():
            return dict(self.probe_result)

        app = create_app(self.root, self.web, guard=self.guard, grobid_probe=probe,
                         grobid_starter=self._starter, which_fn=lambda name: None)
        self.server = TestServer(app)
        self.client = TestClient(self.server)
        await self.client.start_server()
        self.guard.bind(self.server.port)

    async def _call(self, method: str, path: str, body=None):
        response = await self.client.request(method, path, json=body,
                                             headers={TOKEN_HEADER: self.guard.token})
        return response.status, await response.json()

    def _config(self, **kwargs) -> PortableConfig:
        base = {"grobid_launch_cmd": str(self.script)}
        base.update(kwargs)
        return PortableConfig(**base)

    async def asyncTearDown(self):
        if getattr(self, "client", None) is not None:
            await self.client.close()
        self._tmp.cleanup()


class GrobidStatusApiTests(_ApiCase):
    async def test_status_reports_the_configured_base(self):
        await self._start(self._config(grobid_base="http://127.0.0.1:8099"))
        status, body = await self._call("GET", "/api/grobid/status")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertFalse(body["available"])
        self.assertEqual(body["base"], "http://127.0.0.1:8099")
        self.assertTrue(body["launch_configured"])
        self.assertEqual(self.calls, [])

    async def test_status_requires_the_token(self):
        await self._start(self._config())
        response = await self.client.get("/api/grobid/status")
        self.assertEqual(response.status, 401)

    async def test_start_reports_a_missing_command_with_400(self):
        await self._start(self._config(grobid_launch_cmd=""))
        status, body = await self._call("POST", "/api/grobid/start", {})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_GROBID_NO_CMD")

    async def test_start_spawns_and_reports_starting(self):
        await self._start(self._config())
        status, body = await self._call("POST", "/api/grobid/start", {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["started"])
        self.assertTrue(body["starting"])
        self.assertFalse(body["available"])
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(str(self.calls[0]["log_path"]).endswith(LOG_NAME))

    async def test_second_start_is_deduplicated(self):
        await self._start(self._config())
        await self._call("POST", "/api/grobid/start", {})
        status, body = await self._call("POST", "/api/grobid/start", {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["already_starting"])
        self.assertEqual(len(self.calls), 1)

    async def test_start_is_a_no_op_when_grobid_is_already_up(self):
        self.probe_result = {"available": True, "detail": ""}
        await self._start(self._config())
        status, body = await self._call("POST", "/api/grobid/start", {})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["already_running"])
        self.assertEqual(self.calls, [])


class GrobidSettingsApiTests(_ApiCase):
    async def test_settings_expose_the_three_keys(self):
        await self._start(self._config())
        status, body = await self._call("GET", "/api/settings/ui")
        self.assertEqual(status, 200, body)
        for key in ("grobid_base", "grobid_launch_cmd", "grobid_auto_start"):
            self.assertIn(key, body["settings"])

    async def test_patch_persists_a_loopback_base(self):
        await self._start(self._config())
        status, body = await self._call("PATCH", "/api/settings/ui", {
            "grobid_base": "http://localhost:8075/", "grobid_auto_start": True})
        self.assertEqual(status, 200, body)
        saved = load_config(self.paths)
        self.assertEqual(saved.grobid_base, "http://localhost:8075")
        self.assertTrue(saved.grobid_auto_start)

    async def test_patch_refuses_a_remote_base(self):
        await self._start(self._config())
        status, body = await self._call("PATCH", "/api/settings/ui",
                                        {"grobid_base": "http://example.org:8070"})
        self.assertEqual(status, 400, body)
        self.assertEqual(body["error"], "E_CONFIG_GROBID_BASE")
        self.assertEqual(load_config(self.paths).grobid_base, DEFAULT_GROBID_BASE)

    async def test_diagnostics_uses_the_configured_base_with_a_zero_arg_probe(self):
        # 这里是整个 Wave 的兼容红线：旧的 0 参探针替身必须继续被调用。
        await self._start(self._config(grobid_base="http://127.0.0.1:8098"))
        status, body = await self._call("GET", "/api/diagnostics")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["grobid"]["base"], "http://127.0.0.1:8098")
        self.assertFalse(body["grobid"]["available"])


# --------------------------------------------------------------------------- #
# Part 4: discovery 真的用了配置里的地址
# --------------------------------------------------------------------------- #


class DiscoveryBaseTests(unittest.TestCase):
    class _Result:
        status = "ok"
        degraded = False
        message = ""
        entries: list = []

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.paths = init_portable_root(base / "portable")
        self.pdf = base / "paper.pdf"
        self.pdf.write_bytes(b"%PDF-1.4\n% fixture\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _run(self, config, **kwargs):
        from litman.pipeline import orchestrator as orch

        captured = {}

        def fake_load(path, *, use_grobid=True, **inner):
            captured.update(inner)
            captured["use_grobid"] = use_grobid
            return self._Result()

        with mock.patch.object(orch.doi_pdf_source, "load_pdf", fake_load):
            orch.run_discovery(self.pdf, paths=self.paths, config=config, offline=True,
                               **kwargs)
        return captured

    def test_configured_base_reaches_the_pdf_reader(self):
        config = PortableConfig(grobid_base="http://127.0.0.1:8097")
        captured = self._run(config)
        self.assertEqual(captured.get("base"), "http://127.0.0.1:8097")

    def test_explicit_argument_still_wins(self):
        config = PortableConfig(grobid_base="http://127.0.0.1:8097")
        captured = self._run(config, grobid_base="http://127.0.0.1:8096")
        self.assertEqual(captured.get("base"), "http://127.0.0.1:8096")

    def test_use_grobid_false_is_still_forwarded(self):
        captured = self._run(PortableConfig(), use_grobid=False)
        self.assertFalse(captured["use_grobid"])


if __name__ == "__main__":
    unittest.main()
