"""V4.0 Wave 35A：中文文献底座（``work_key`` 解耦 / 中文题录解析 / 中文 PDF 身份加固）。

这一波只动后端（``src/`` + ``tests/``），目标是让"没有 DOI 的中文文献"从**题录
进来**到**归档落盘**整条链路都能走通，同时一点不碰英文链路。因此验收分五块，
每块守一条会被人真实踩到的边界：

1. **身份**：``BibRecord`` 新增七个字段后，旧 dict 仍然 100% ``from_dict`` 得回去；
   ``compute_work_key`` 与库里的 ``works.fingerprint`` 逐字节同源；**有 DOI 的记录
   身份一个字符都不变**（裸 DOI，不加前缀）。
2. **解析**：五种中文输入（RefWorks / RIS / EndNote / NoteExpress / GB/T 7714）
   都能出题名、作者、年份、刊名或授予单位、平台标识；UTF-8 与 GB18030 都能读。
3. **分流**：中英混合引文按原序拆开，中文走 ``cn_parser``、英文仍走 DOFE。
4. **链路**：无 DOI 的已确认中文题录能入队（不再 ``E_RECORD_UNCONFIRMED``）、
   跨文件按平台标识去重、Stage-2 干净地记成"无可用源"并落进未完成清单、
   Stage-3 回收 PDF 后按 ``zh_pinyin`` 目录与 ``{作者} - {年份} - {标题}.pdf``
   归档，重复导入不再建第二个 works。
5. **闸门**：中文单字姓``张``严格拦住；``张  三`` 这种排版空格仍然命中；缺年份
   的学位论文凭"≥6 汉字题名 + 完整姓名 + 授予单位"命中，英文旧用例逐字不变。

全程离线：发现一律 ``offline=True``，Stage-2 注入桩源链与桩下载器（一旦被调用
就抛异常，用来证明"无 DOI 条目根本没发过请求"），PDF 校验用假后端。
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

from aiohttp import ClientSession  # noqa: E402

from litman.archive import archiver  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.db.database import compute_work_fingerprint  # noqa: E402
from litman.discovery import cn_parser  # noqa: E402
from litman.discovery.bib_record import (  # noqa: E402
    BibRecord,
    compute_work_key,
    normalize_external_ids,
)
from litman.pipeline.discovery_store import DiscoverySessionStore  # noqa: E402
from litman.pipeline.orchestrator import (  # noqa: E402
    BATCH_SUFFIXES,
    classify_input,
    execute_bib_records,
    run_discovery,
)
from litman.portable import init_portable_root  # noqa: E402
from litman.reporting import export_unresolved_manifest  # noqa: E402
from litman.server.app import start_server  # noqa: E402
from litman.server.pipeline_manager import PipelineManager  # noqa: E402
from litman.server.task_runner import TASKS, TERMINAL  # noqa: E402
from litman.validation.identity import (  # noqa: E402
    WorkTarget,
    cjk_title_similarity,
    classify_identity,
    cn_author_hit,
    extract_cn_first_author,
)

TOKEN_HEADER = "X-Litman-Token"

TITLE = "深度学习在教学设计中的应用研究"
AUTHOR = "张三"
INSTITUTION = "北京师范大学"
YEAR = 2023

REFWORKS = """RT Dissertation/Thesis
SR 1
A1 张三
AD 北京师范大学教育学部
T1 深度学习在教学设计中的应用研究
YR 2023
PB 北京师范大学
K1 深度学习;教学设计
AB 本文研究深度学习在教学设计中的应用路径。
LK https://kns.cnki.net/kcms/detail/detail.aspx?dbcode=CDFD&dbname=CDFD2023&filename=1023123456.nh
ER
"""

RIS = """TY  - JOUR
AU  - 李四
AU  - 王五
TI  - 人工智能赋能教育评价研究
JO  - 教育研究
PY  - 2024
VL  - 45
IS  - 3
SP  - 12
EP  - 25
DO  - 10.1234/jyyj.2024.03.002
UR  - https://kns.cnki.net/kcms/detail/detail.aspx?dbcode=CJFD&dbname=CJFD2024&filename=JYYJ202401002
ER  -
"""

ENW = """%0 Journal Article
%A 李四
%A 王五
%T 人工智能赋能教育评价研究
%J 教育研究
%D 2024
%V 45
%N 3
%P 12-25
%R 10.1234/jyyj.2024.03.002
%U https://kns.cnki.net/kcms/detail/detail.aspx?dbcode=CJFD&dbname=CJFD2024&filename=JYYJ202401002

"""

NOTEEXPRESS = """{Reference Type}: Journal Article
{Title}: 人工智能赋能教育评价研究
{Author}: 李四;王五
{Journal}: 教育研究
{Year}: 2024
{Volume}: 45
{Issue}: 3
{Pages}: 12-25
{DOI}: 10.1234/jyyj.2024.03.002
{URL}: https://d.wanfangdata.com.cn/periodical/jyyj202403002

"""


def record(**fields) -> BibRecord:
    return BibRecord(**fields)


def _write(path: Path, text: str, encoding: str = "utf-8") -> Path:
    path.write_text(text, encoding=encoding, newline="\n")
    return path


# --------------------------------------------------------------------------- #
# 假后端：只回固定页码文本，不碰真实 PDF（零依赖、零告警）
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
    """``page_text`` 返回给定文本，``metadata`` 故意留空（模拟中文 PDF 无内嵌属性）。"""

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


def thesis_pages() -> list:
    """一份中文硕士论文的封面页 + 正文页（身份闸门要看的就是这些字）。"""
    cover = "\n".join([
        INSTITUTION,
        "硕士学位论文",
        TITLE,
        "%s" % AUTHOR,
        str(YEAR),
    ])
    body = "\n".join([
        "第一章 绪论",
        "本文讨论深度学习在教学设计中的应用路径，作者%s。" % AUTHOR,
        "第 45 卷第 3 期",
    ])
    return [cover, body]


# --------------------------------------------------------------------------- #
# 桩：源链与下载器一旦被调用就炸，证明"无 DOI 条目没发过任何请求"
# --------------------------------------------------------------------------- #
class _ClosingDatabase:
    """把 ``Database`` 包成上下文管理器——出了 ``with`` 立刻放锁。"""

    def __init__(self, root):
        self._database = Database(root)

    def __enter__(self):
        return self._database

    def __exit__(self, *exc_info):
        self._database.close()
        return False


class _StubChain:
    name = "stub"
    enabled = False
    allow_prefetch = False
    order: tuple = ()

    def collect_candidates(self, doi, **_kwargs):
        raise AssertionError("无 DOI 条目不得进入候选收集：%r" % (doi,))


class _NoDownload:
    def download(self, *_args, **_kwargs):
        raise AssertionError("无 DOI 条目不得发起下载")

    def close(self):
        pass


# --------------------------------------------------------------------------- #
# 1. BibRecord：新字段、身份键、入队判定
# --------------------------------------------------------------------------- #
class BibRecordWorkKeyTests(unittest.TestCase):
    def test_a_legacy_dict_still_round_trips(self):
        legacy = {"doi": "10.1038/NATURE14539", "title": "Deep learning",
                  "confirmation_status": "confirmed", "tier": "A"}
        parsed = BibRecord.from_dict(legacy)
        self.assertEqual(parsed.doi, "10.1038/nature14539")
        payload = parsed.to_dict()
        for name in ("external_ids", "source_url", "doc_type", "degree", "institution",
                     "language", "work_key", "issue"):
            self.assertIn(name, payload, "新字段必须出现在 to_dict 里")
        self.assertEqual(payload["external_ids"], {})
        again = BibRecord.from_dict(payload)
        self.assertEqual(again, parsed, "to_dict → from_dict 必须完全还原")

    def test_external_ids_accept_dicts_pairs_and_database_columns(self):
        self.assertEqual(normalize_external_ids({"CNKI_ID": " X "}), (("cnki", "X"),))
        self.assertEqual(normalize_external_ids([["cnki", "X"], ("cnki", "Y")]),
                         (("cnki", "X"),), "同键只留第一条")
        self.assertEqual(normalize_external_ids((("vip_id", "9"),)), (("cqvip", "9"),))
        self.assertEqual(normalize_external_ids(None), ())

    def test_a_doi_work_key_is_the_bare_doi_and_never_changes(self):
        parsed = record(doi="10.1038/NATURE14539", confirmation_status="confirmed")
        self.assertEqual(parsed.work_key, "10.1038/nature14539",
                         "有 DOI 的身份必须还是裸 DOI——加前缀等于让老文献换身份")
        self.assertEqual(parsed.item_key, "10.1038/nature14539")
        self.assertEqual(compute_work_key({"doi": "10.1038/NATURE14539"}),
                         "10.1038/nature14539")
        self.assertEqual(compute_work_key({"doi": "10.1038/x"}, doi_prefix=True), "doi:10.1038/x")

    def test_platform_ids_become_namespaced_keys_in_priority_order(self):
        parsed = record(confirmation_status="confirmed",
                        external_ids=(("wanfang", "WF1"), ("cnki", "CJFD2024:X")))
        self.assertEqual(parsed.work_key, "cnki:CJFD2024:X", "知网优先于万方")
        self.assertEqual(parsed.item_key, "cnki:CJFD2024:X")
        # 维普沿用 Wave 15 的 ``vip:`` 命名空间，绝不另造 ``cqvip:``
        vip = record(confirmation_status="confirmed", external_ids={"cqvip": "7100123"})
        self.assertEqual(vip.work_key, "vip:7100123")
        ncpssd = record(confirmation_status="confirmed", external_ids={"ncpssd": "N1"})
        self.assertEqual(ncpssd.work_key, "ncpssd:N1")

    def test_the_fingerprint_is_byte_identical_to_the_database_one(self):
        derived = compute_work_key({"title": "基因编辑技术", "first_author_family": "张三",
                                    "year": 2024})
        expected = compute_work_fingerprint(title="基因编辑技术", first_author_family="张三",
                                            year=2024)
        self.assertEqual(derived, expected)
        self.assertTrue(derived.startswith("fp:"))
        self.assertEqual(len(derived), 3 + 16)
        self.assertEqual(compute_work_key({"title": ""}), "")

    def test_queueability_needs_more_than_a_title(self):
        self.assertTrue(record(doi="10.1/x", confirmation_status="confirmed").is_queueable)
        self.assertTrue(record(confirmation_status="confirmed",
                               external_ids={"cnki": "X"}).is_queueable)
        self.assertTrue(record(title="基因编辑", first_author_family="张三", year=2024,
                               confirmation_status="confirmed").is_queueable)
        self.assertFalse(record(title="只有标题", confirmation_status="confirmed").is_queueable,
                         "光秃秃的标题查不到也认不回，不能进队列")
        self.assertFalse(record(doi="10.1/x", confirmation_status="review").is_queueable)
        self.assertFalse(record(title="基因编辑", first_author_family="张三",
                                confirmation_status="confirmed").is_queueable,
                         "缺年份就不算齐备")

    def test_database_columns_are_the_ones_the_archive_layer_writes(self):
        parsed = record(external_ids=(("cnki", "X"), ("cqvip", "9"), ("cstr", "C1")))
        self.assertEqual(parsed.db_external_ids(),
                         {"cnki_id": "X", "vip_id": "9", "cstr": "C1"})


# --------------------------------------------------------------------------- #
# 2. 五种中文格式
# --------------------------------------------------------------------------- #
class CnExportParserTests(unittest.TestCase):
    def test_detect_format_reads_content_not_suffix(self):
        self.assertEqual(cn_parser.detect_bib_format(REFWORKS), "refworks")
        self.assertEqual(cn_parser.detect_bib_format(RIS), "ris")
        self.assertEqual(cn_parser.detect_bib_format(ENW), "endnote")
        self.assertEqual(cn_parser.detect_bib_format(NOTEEXPRESS), "noterexpress")
        self.assertEqual(cn_parser.detect_bib_format("10.1000/abc\n10.1000/def\n"), "")
        self.assertEqual(cn_parser.detect_bib_format(
            "[1] 张三. 论文题目[J]. 教育研究, 2024, 45(3): 12-25.\n"), "")

    def test_refworks_thesis_carries_degree_institution_and_the_cnki_id(self):
        [parsed] = cn_parser.parse_bib_export_text(REFWORKS)
        self.assertEqual(parsed.title, TITLE)
        self.assertEqual(parsed.first_author_family, AUTHOR)
        self.assertEqual(parsed.year, YEAR)
        self.assertEqual(parsed.kind, "ARTICLE", "works.kind 只有三档，学位论文仍是 ARTICLE")
        self.assertEqual(parsed.doc_type, "THESIS")
        self.assertEqual(parsed.institution, INSTITUTION, "PB 优先于代院系的 AD")
        self.assertEqual(dict(parsed.external_ids), {"cnki": "CDFD2023:1023123456.nh"})
        self.assertEqual(parsed.language, "zh")
        self.assertEqual(parsed.confirmation_status, "confirmed")
        self.assertEqual(parsed.decided_by, "auto")
        self.assertEqual(parsed.tier, "A")
        self.assertTrue(parsed.source_url.startswith("https://kns.cnki.net/"))

    def test_ris_reads_pages_pairs_and_marks_a_doi_record_direct(self):
        parsed = cn_parser.parse_bib_export_text(RIS)[0]
        self.assertEqual(parsed.doi, "10.1234/jyyj.2024.03.002")
        self.assertEqual(parsed.title, "人工智能赋能教育评价研究")
        self.assertEqual(parsed.authors, ("李四", "王五"))
        self.assertEqual(parsed.journal, "教育研究")
        self.assertEqual(parsed.volume, "45")
        self.assertEqual(parsed.issue, "3")
        self.assertEqual(parsed.pages, "12-25", "SP + EP 合成页码范围")
        self.assertEqual(parsed.tier, "DIRECT")
        self.assertEqual(parsed.decided_by, "direct_doi")
        self.assertEqual(dict(parsed.external_ids), {"cnki": "CJFD2024:JYYJ202401002"})

    def test_endnote_tagged_export_parses_the_same_record(self):
        parsed = cn_parser.parse_bib_export_text(ENW)[0]
        self.assertEqual(parsed.title, "人工智能赋能教育评价研究")
        self.assertEqual(parsed.volume, "45")
        self.assertEqual(parsed.issue, "3")
        self.assertEqual(parsed.pages, "12-25")
        self.assertEqual(parsed.doi, "10.1234/jyyj.2024.03.002")
        self.assertEqual(dict(parsed.external_ids), {"cnki": "CJFD2024:JYYJ202401002"})

    def test_noterexpress_export_extracts_the_wanfang_id(self):
        parsed = cn_parser.parse_bib_export_text(NOTEEXPRESS)[0]
        self.assertEqual(parsed.title, "人工智能赋能教育评价研究")
        self.assertEqual(parsed.authors, ("李四", "王五"), "分号分隔的作者必须拆开")
        self.assertEqual(parsed.journal, "教育研究")
        self.assertEqual(dict(parsed.external_ids), {"wanfang": "jyyj202403002"})

    def test_a_gb18030_export_file_is_read_not_mangled(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cnki.txt"
            path.write_bytes(REFWORKS.encode("gb18030"))
            [parsed] = cn_parser.parse_bib_export(path)
            self.assertEqual(parsed.title, TITLE)
            self.assertEqual(parsed.institution, INSTITUTION)


class Gb7714ParserTests(unittest.TestCase):
    def test_journal_article(self):
        parsed = cn_parser.parse_gb7714_entry(
            "[1] 张三, 李四. 人工智能赋能教育评价研究[J]. 教育研究, 2024, 45(3): 12-25.")
        self.assertEqual(parsed.title, "人工智能赋能教育评价研究")
        self.assertEqual(parsed.authors, ("张三", "李四"))
        self.assertEqual(parsed.first_author_family, "张三")
        self.assertEqual(parsed.journal, "教育研究")
        self.assertEqual(parsed.year, 2024)
        self.assertEqual(parsed.volume, "45")
        self.assertEqual(parsed.issue, "3")
        self.assertEqual(parsed.pages, "12-25")
        self.assertEqual(parsed.doc_type, "JOURNAL")
        self.assertEqual(parsed.confirmation_status, "review", "人打的引文没有权威源复核")
        self.assertEqual(parsed.tier, "B", "题名+作者+年份+刊名齐全才配 B 档")

    def test_thesis_carries_the_granting_institution(self):
        parsed = cn_parser.parse_gb7714_entry(
            "[2] 王五. 深度学习在教学设计中的应用研究[D]. 北京: 北京师范大学, 2023.")
        self.assertEqual(parsed.kind, "ARTICLE")
        self.assertEqual(parsed.doc_type, "THESIS")
        self.assertEqual(parsed.institution, "北京师范大学")
        self.assertEqual(parsed.year, 2023)
        self.assertIsNone(parsed.doi)

    def test_book_keeps_pages_and_publisher(self):
        parsed = cn_parser.parse_gb7714_entry(
            "[3] 赵六. 现代教育技术导论[M]. 北京: 高等教育出版社, 2022: 45-60.")
        self.assertEqual(parsed.kind, "BOOK")
        self.assertEqual(parsed.institution, "高等教育出版社")
        self.assertEqual(parsed.pages, "45-60")

    def test_online_variants_dois_and_odd_numbering(self):
        parsed = cn_parser.parse_gb7714_entry(
            "（4）钱七．教育评价新论[J/OL]．教育研究，2025，46(2)：33-40．"
            "DOI:10.1234/abcd.2025.02.004.")
        self.assertEqual(parsed.title, "教育评价新论", "全角标点与圆括号序号都要认")
        self.assertEqual(parsed.doi, "10.1234/abcd.2025.02.004")
        self.assertEqual(parsed.pages, "33-40")
        self.assertEqual(parsed.confirmation_status, "review",
                         "带 DOI 只是让它能被核查，不是把它直接判成已确认")

    def test_an_incomplete_citation_drops_to_c_tier(self):
        parsed = cn_parser.parse_gb7714_entry("张三. 教育评价新论[J]. 2024.")
        self.assertEqual(parsed.tier, "C", "缺刊名的引文只能算 C 档")
        self.assertEqual(parsed.confirmation_status, "review")

    def test_a_non_citation_line_is_refused_rather_than_guessed(self):
        self.assertIsNone(cn_parser.parse_gb7714_entry("这是一段没有任何类型标识的中文"))
        self.assertIsNone(cn_parser.parse_gb7714_entry("Smith, J. Deep learning. Nature, 2015."))

    def test_a_numbered_list_parses_every_entry(self):
        text = ("[1] 张三, 李四. 人工智能赋能教育评价研究[J]. 教育研究, 2024, 45(3): 12-25.\n"
                "[2] 王五. 深度学习在教学设计中的应用研究[D]. 北京: 北京师范大学, 2023.\n"
                "\n"
                "[3] 赵六. 现代教育技术导论[M]. 北京: 高等教育出版社, 2022: 45-60.\n")
        records = cn_parser.parse_gb7714_text(text)
        self.assertEqual([item.title for item in records],
                         ["人工智能赋能教育评价研究", "深度学习在教学设计中的应用研究",
                          "现代教育技术导论"])


# --------------------------------------------------------------------------- #
# 3. 中英混合分流
# --------------------------------------------------------------------------- #
class MixedCitationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_classify_input_sees_bib_exports_by_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.assertEqual(classify_input(_write(base / "a.ris", RIS)), "bib_export")
            self.assertEqual(classify_input(_write(base / "a.enw", ENW)), "bib_export")
            self.assertEqual(classify_input(_write(base / "a.txt", REFWORKS)), "bib_export")
            self.assertEqual(classify_input(_write(base / "b.txt", "10.1000/abc\n")), "doi_list")
            self.assertEqual(classify_input(_write(
                base / "c.txt", "[1] 张三. 论文[J]. 教育研究, 2024, 45(3): 12-25.\n")), "text")
            self.assertIn(".ris", BATCH_SUFFIXES)
            self.assertIn(".enw", BATCH_SUFFIXES)

    def test_a_bib_export_file_becomes_confirmed_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "cnki.txt", REFWORKS)
            result = run_discovery(path, paths=self.paths, offline=True)
            self.assertEqual(result.input_kind, "bib_export")
            self.assertEqual(len(result.records), 1)
            self.assertEqual(result.records[0].doc_type, "THESIS")
            self.assertEqual(result.confirmed, result.records)
            self.assertEqual(result.tier_counts.get("A"), 1)

    def test_chinese_and_english_citations_keep_their_original_order(self):
        text = "\n".join([
            "[1] 张三, 李四. 人工智能赋能教育评价研究[J]. 教育研究, 2024, 45(3): 12-25.",
            "Smith, J. Chromatin assembly pathways in dividing cells. "
            "Journal of Cell Biology, 2020, 219(4): 1-20.",
            "[2] 王五. 深度学习在教学设计中的应用研究[D]. 北京: 北京师范大学, 2023.",
        ])
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "mixed.txt", text)
            result = run_discovery(path, paths=self.paths, offline=True)
            self.assertEqual(len(result.records), 3, "三条引文，一条也不能丢")
            self.assertEqual(result.records[0].title, "人工智能赋能教育评价研究")
            self.assertEqual(result.records[0].source, "gb7714")
            self.assertIn("chromatin", result.records[1].title.casefold(),
                          "英文那条仍由 DOFE 解析")
            self.assertNotEqual(result.records[1].source, "gb7714")
            self.assertEqual(result.records[2].doc_type, "THESIS")

    def test_a_pure_english_text_file_still_takes_the_old_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = _write(Path(tmp) / "en.txt",
                          "Smith, J. Deep learning in nature. Nature, 2015, 521(7553): 436-444.\n")
            result = run_discovery(path, paths=self.paths, offline=True)
            self.assertEqual(len(result.records), 1)
            self.assertEqual(result.records[0].confirmation_status, "review")
            self.assertNotEqual(result.records[0].source, "gb7714")

    def test_an_unparseable_chinese_line_is_reported_not_waved_through(self):
        plan, notes = cn_parser.split_bilingual_citations("这一段中文没有任何类型标识\n")
        self.assertEqual(plan, [])
        self.assertEqual(len(notes), 1)
        self.assertIn("跳过", notes[0])


# --------------------------------------------------------------------------- #
# 4. 端到端：入队 → Stage-2 → 未完成清单 → Stage-3 回收归档
# --------------------------------------------------------------------------- #
class NoDoiEndToEndTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        self.library_dir = base / "lib-cn"
        self.library_dir.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")

        self.register_library()

        self.manager = PipelineManager(self.root, execute_fn=self._execute)
        self.handle = await start_server(self.root, self.web,
                                         pipeline_manager=self.manager)
        self.base_url = "http://127.0.0.1:%d" % self.handle.port
        self.session = ClientSession()
        self.runner = self.handle.app[TASKS]

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self.manager.shutdown(timeout=5.0)
        self._tmp.cleanup()

    # -- helpers ------------------------------------------------------------
    def register_library(self) -> None:
        """注册学科库。``Database`` 持有排他锁，所以只在这几行里开着。"""
        database = Database(self.root)
        try:
            database.register_library("lib-cn", "中文库", str(self.library_dir))
        finally:
            database.close()

    def open_db(self):
        """短连接：``Database`` 持有排他锁，检查完立刻关。"""
        return _ClosingDatabase(self.root)

    @staticmethod
    def _execute(db, paths, config, library_id, records, **_kwargs):
        """真实 Stage-2，但源链与下载器都是"一调就炸"的桩。"""
        return execute_bib_records(db, paths, config, library_id, records,
                                   source_chain=_StubChain(),
                                   downloader=_NoDownload(),
                                   allow_network=True,
                                   should_stop=_kwargs.get("should_stop"),
                                   on_progress=_kwargs.get("on_progress"))

    def headers(self) -> dict:
        return {TOKEN_HEADER: self.handle.token}

    async def post(self, path: str, payload: dict):
        async with self.session.post(self.base_url + path, json=payload,
                                     headers=self.headers()) as response:
            return response.status, await response.json()

    async def await_pipeline(self, timeout: float = 60.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.manager.state not in ("RUNNING", "STOPPING"):
                return
            await asyncio.sleep(0.02)
        self.fail("stage-2 did not settle")

    def _session_with_one_thesis(self) -> str:
        """模拟"题录导入"这一段的落盘：两个文件各导一次同一个知网号。"""
        store = DiscoverySessionStore(self.root)
        session_id = store.create_session([], options={"offline": True})
        [parsed] = cn_parser.parse_bib_export_text(REFWORKS, source="cnki.txt")
        store.record_file_result(session_id, 1, display_name="cnki.txt", records=[parsed])
        store.record_file_result(session_id, 2, display_name="again.txt", records=[parsed])
        return session_id

    # -- the chain ----------------------------------------------------------
    async def test_a_doi_less_confirmed_record_is_queued_and_lands_in_unresolved(self):
        store = DiscoverySessionStore(self.root)
        session_id = self._session_with_one_thesis()
        rows = store.all_rows(session_id)
        self.assertEqual(len(rows), 1, "同一个知网号跨文件必须折叠成一行")
        self.assertEqual(rows[0]["source_count"], 2)
        self.assertEqual(rows[0]["work_key"], "cnki:CDFD2023:1023123456.nh")

        status, body = await self.post("/api/pipeline/start",
                                       {"library_id": "lib-cn", "session_id": session_id})
        self.assertEqual(status, 202, "无 DOI 的已确认中文条目必须能入队：%s" % (body,))
        self.assertEqual(body["total"], 1)
        await self.await_pipeline()

        snapshot = self.manager.snapshot()
        self.assertEqual(snapshot["counts"]["failed"], 1)
        self.assertEqual(snapshot["counts"]["total"], 1)

        await asyncio.sleep(0.05)
        with self.open_db() as database:
            rows = database._conn.execute(
                "SELECT doi_key, stage, state, error_code FROM job_items ORDER BY id").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["doi_key"], "cnki:CDFD2023:1023123456.nh",
                             "job_items.doi_key 装的是命名空间键，不是一个假 DOI")
            self.assertEqual(rows[0]["state"], "FAILED")
            self.assertEqual(rows[0]["error_code"], "E_NO_DOI_SOURCE")

            work = database._conn.execute(
                "SELECT doi, title, kind, external_ids_json, fingerprint FROM works").fetchone()
            self.assertIsNone(work["doi"])
            self.assertEqual(work["title"], TITLE, "书目元数据必须先进库，否则清单带不出标题")
            self.assertEqual(work["kind"], "ARTICLE")
            self.assertIn("CDFD2023", work["external_ids_json"])
            self.assertTrue((work["fingerprint"] or "").startswith("fp:"),
                            "知网号进 external_ids_json；fingerprint 列存 title+作者+年的确定性指纹")

            job_id = int(database.get_latest_job_id())
            manifest_path = Path(self._tmp.name) / "unresolved.json"
            export_unresolved_manifest(database, job_id, manifest_path)
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["unresolved_count"], 1)
            [item] = payload["items"]
            self.assertIsNone(item["doi"])
            self.assertEqual(item["work_key"], "cnki:CDFD2023:1023123456.nh")
            self.assertEqual(item["external_ids"], {"cnki_id": "CDFD2023:1023123456.nh"})
            self.assertEqual(item["title"], TITLE)
            self.assertEqual(item["year"], YEAR)
            self.assertEqual(item["doc_type"], "THESIS")
            self.assertEqual(item["institution"], INSTITUTION)
            self.assertTrue(item["source_url"].startswith("https://kns.cnki.net/"))
            self.assertTrue(item["suggested_filename"].startswith("cnki__"))

            # ---- Stage-3：用户在知网手动下载了 PDF，交回暂存目录 ----
            staging = Path(self._tmp.name) / "staging"
            staging.mkdir()
            (staging / "download.pdf").write_bytes(b"%PDF-1.7\n% fake payload\n")
            backend = _FakeBackend(thesis_pages())
            first = archiver.import_manual_directory(
                database, staging, "lib-cn", job_id=job_id,
                allow_single_page=True, validator_backend=backend)
            self.assertEqual(first["imported"], 1, first)
            [entry] = first["items"]
            self.assertEqual(entry["status"], "SUCCESS", entry)
            self.assertEqual(entry["rel_path"],
                             "Zh/%s - %d - %s.pdf" % (AUTHOR, YEAR, TITLE),
                             "归档必须按 zh_pinyin 目录 + {作者} - {年份} - {标题}.pdf")

            second = archiver.import_manual_directory(
                database, staging, "lib-cn", job_id=job_id,
                allow_single_page=True, validator_backend=backend)
            self.assertEqual(second["imported"], 0)
            self.assertEqual(second["items"][0]["status"], "ALREADY_ARCHIVED",
                             "二次回收不许覆盖，也不许再建一个 works")

            self.assertEqual(database._conn.execute(
                "SELECT COUNT(*) AS n FROM works").fetchone()["n"], 1)
            self.assertEqual(database._conn.execute(
                "SELECT COUNT(*) AS n FROM work_files").fetchone()["n"], 1)
            self.assertTrue((self.library_dir / entry["rel_path"]).is_file())

    async def test_a_title_only_confirmed_record_is_still_refused(self):
        store = DiscoverySessionStore(self.root)
        session_id = store.create_session([], options={"offline": True})
        store.record_file_result(session_id, 1, display_name="a.txt", records=[
            record(title="只有标题", confirmation_status="confirmed", tier="C")])
        status, body = await self.post("/api/pipeline/start",
                                       {"library_id": "lib-cn", "session_id": session_id})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_BAD_RECORDS",
                         "只有标题的记录连导出都过不去")


# --------------------------------------------------------------------------- #
# 5. 中文 PDF 身份闸门
# --------------------------------------------------------------------------- #
class CnIdentityGateTests(unittest.TestCase):
    def test_single_character_surnames_are_never_a_name(self):
        self.assertEqual(extract_cn_first_author("张"), "")
        self.assertEqual(extract_cn_first_author("张三"), "张三")
        self.assertEqual(extract_cn_first_author("张三1*"), "张三")
        self.assertEqual(extract_cn_first_author("张三, 李四"), "张三")
        self.assertEqual(extract_cn_first_author("王小明（北京大学）"), "王小明")
        self.assertEqual(extract_cn_first_author("Zhang, San"), "")

    def test_cn_author_hit_tolerates_typesetting_spaces(self):
        self.assertTrue(cn_author_hit("张三", "作者：张  三"))
        self.assertTrue(cn_author_hit("王小明", "王 小 明\n北京大学"))
        self.assertTrue(cn_author_hit("张三", "张三"))
        self.assertFalse(cn_author_hit("张", "张老师 张三丰"), "单字姓绝不靠一个汉字放行")
        self.assertFalse(cn_author_hit("李四", "作者：张三"))

    def test_one_common_character_does_not_open_the_gate(self):
        target = WorkTarget(title=TITLE, first_author_family="张", year=YEAR)
        corpus = "\n".join([TITLE, "张老师团队", str(YEAR)])
        result = classify_identity({}, corpus, target)
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE",
                         "只有一个'张'字就放行，等于对所有中文 PDF 放行")
        self.assertFalse(result.evidence["fields"]["author_family_found"])

    def test_full_name_and_title_and_year_match(self):
        target = WorkTarget(title=TITLE, first_author_family=AUTHOR, year=YEAR)
        result = classify_identity({}, "\n".join([TITLE, "作者：张  三", str(YEAR)]), target)
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")
        self.assertTrue(result.evidence["fields"]["author_family_found"])

    def test_a_thesis_without_a_year_uses_the_granting_institution(self):
        target = WorkTarget(title=TITLE, first_author_family=AUTHOR,
                            institution=INSTITUTION)
        corpus = "\n".join([TITLE, INSTITUTION, "硕士学位论文 张三"])
        self.assertGreaterEqual(max_line_score(TITLE, corpus), 0.85)
        result = classify_identity({}, corpus, target)
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")
        self.assertEqual(result.evidence["reason"], "composite_fields_evidence")
        self.assertTrue(result.evidence["fields"]["institution_found"])
        self.assertTrue(result.evidence["fields"]["thesis_with_degree"])

    def test_a_short_chinese_title_without_a_year_stays_insufficient(self):
        target = WorkTarget(title="深度学习", first_author_family=AUTHOR,
                            institution=INSTITUTION)
        corpus = "\n".join(["深度学习", INSTITUTION, "硕士学位论文 张三"])
        result = classify_identity({}, corpus, target)
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE",
                         "不足 6 个汉字的标题不足以当高精度证据")

    def test_journal_but_no_author_is_still_refused(self):
        target = WorkTarget(title=TITLE, first_author_family="李四", year=None,
                            journal="教育研究", volume="45", pages="12-25")
        corpus = "\n".join([TITLE, "教育研究 第45卷 12-25", "作者：张三"])
        result = classify_identity({}, corpus, target)
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE")

    def test_english_cases_are_unchanged(self):
        target = WorkTarget(title="Chromatin assembly pathways in dividing cells",
                            first_author_family="Smith", year=2020)
        corpus = "\n".join(["Chromatin assembly pathways in dividing cells",
                            "J. Smith", "2020"])
        self.assertEqual(classify_identity({}, corpus, target).method,
                         "MATCHED_BY_COMPOSITE_EVIDENCE")

        missing_year = WorkTarget(title="Chromatin assembly pathways in dividing cells",
                                  first_author_family="Smith", journal="Journal of Cell Biology",
                                  volume="219", pages="1-20")
        corpus = "\n".join(["Chromatin assembly pathways in dividing cells",
                            "Smith", "Journal of Cell Biology", "Vol. 219", "pp. 1-20",
                            "Fall"])
        self.assertEqual(classify_identity({}, corpus, missing_year).method,
                         "MATCHED_BY_COMPOSITE_EVIDENCE")

        weak = WorkTarget(title="Chromatin assembly pathways in dividing cells",
                          first_author_family="Smith")
        corpus = "\n".join(["Chromatin assembly pathways in dividing cells", "Smith"])
        self.assertEqual(classify_identity({}, corpus, weak).method, "INSUFFICIENT_EVIDENCE",
                         "只有标题+作者的英文条目仍然不能放行")


def max_line_score(title: str, corpus: str) -> float:
    """与 ``classify_identity`` 同一个取法：逐行比，取最高分。"""
    scores = [cjk_title_similarity(title, line) for line in corpus.splitlines()]
    return max((score for score in scores if score is not None), default=0.0)


if __name__ == "__main__":
    unittest.main()
