"""V3.2 Wave 15: Chinese literature as a first-class citizen.

六组契约，各自守一件事：

1. **拼音分桶**（``zh_pinyin`` + ``naming.classify_directory``）——中文姓氏按
   读音归目录，``张三`` 与 ``Zhang`` 落在同一个 ``Zh/``；
2. **Schema v4**——``works`` 多出身份/摘要四列，``works_fts_cjk`` trigram 索引
   与英文索引并存，旧库迁移前留一份 ``pre-v4-*`` 备份且只留一次；
3. **混合搜索**——≥3 个汉字走 trigram 短语、1–2 个走 LIKE，摘要与外部标识也
   是可搜索面；
4. **CJK 守卫与 CNKI 采纳**——2-gram 标题分词、跨文种姓氏比对、``标题_作者``
   文件名与 ``CSTR:`` / ``文章编号:`` 前置信息；
5. **非 DOI 贯通**——``fp:``/``cstr:``/``cnki:`` 身份在 upsert、清单导出、
   ``manual-import`` 与 ``archive_verified`` 之间首尾贯通，重复导入不新增作品；
6. **详情面板**——外部标识徽章与可折叠摘要真的接在数据上（源码级契约 + 类型）。
"""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))
from tests.ui_source import read_page_source  # noqa: E402

try:
    import pymupdf
except ImportError:  # pragma: no cover
    pymupdf = None

# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402

from litman.adoption.extract import (  # noqa: E402
    Identity, external_ids_from_front_text, parse_filename_identity,
)
from litman.archive import ArchiveError  # noqa: E402
from litman.archive import archiver  # noqa: E402
from litman.archive import metadata_guard  # noqa: E402
from litman.archive import zh_pinyin  # noqa: E402
from litman.archive.naming import NamingError, build_name, classify_directory  # noqa: E402
from litman.db import database as database_module  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import clear_portable_cache  # noqa: E402
from litman.reporting import (  # noqa: E402
    MANIFEST_SCHEMA, WORK_KEY_PREFIXES, collect_unresolved, export_unresolved_manifest,
    publisher_hint_for, suggested_staging_filename, work_key_filename,
)
from litman.server import library_api  # noqa: E402
from litman.validation import WorkTarget, validate_candidate  # noqa: E402
from litman.validation.identity import (  # noqa: E402
    TITLE_MATCH_THRESHOLD, classify_identity, cjk_bigrams, cjk_title_similarity, has_cjk,
)

REPO = SOURCE


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def make_pdf(path: Path, lines, pages: int = 2) -> Path:
    """合成一份能抽出中文的多页 PDF；其余页只放正文，避开单页预览拦截。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page()
        y = 72
        for line in (lines if index == 0 else ["正文续页。"]):
            page.insert_text((72, y), line, fontname="china-ss", fontsize=12)
            y += 20
    doc.save(str(path))
    doc.close()
    return path


# --------------------------------------------------------------------------- #
# 1. 拼音姓氏分桶
# --------------------------------------------------------------------------- #
class PinyinBuckets(unittest.TestCase):
    """``张三`` 和 ``Zhang`` 必须落进同一个目录，否则中英混排的库无法浏览。"""

    def test_common_surnames_use_the_surname_reading(self):
        for name, bucket in (("张三", "Zh"), ("王小明", "Wa"), ("李四", "Li"),
                             ("赵六", "Zh"), ("陈七", "Ch"), ("周八", "Zh")):
            with self.subTest(name=name):
                self.assertEqual(zh_pinyin.zh_surname_bucket(name), bucket)

    def test_polyphonic_surnames_are_decided_not_guessed(self):
        # 这些字单看都是多音字；作为姓氏时的读法写进了 POLYPHONIC_OVERRIDES。
        for name, bucket, reading in (("曾某某", "Ze", "Zeng"),
                                      ("单田芳", "Sh", "Shan"),
                                      ("仇英", "Qi", "Qiu"),
                                      ("解缙", "Xi", "Xie"),
                                      ("查良镛", "Zh", "Zha"),
                                      ("区锦", "Ou", "Ou"),
                                      ("朴树", "Pi", "Piao")):
            with self.subTest(name=name):
                self.assertEqual(zh_pinyin.zh_surname_bucket(name), bucket)
                found = zh_pinyin.extract_zh_surname(name)
                self.assertIsNotNone(found)
                self.assertEqual(found[1], reading)

    def test_single_letter_readings_still_produce_a_folder(self):
        for name, bucket in (("阿城", "A"), ("鄂伦", "E"), ("欧阳修", "Ou")):
            with self.subTest(name=name):
                self.assertEqual(zh_pinyin.zh_surname_bucket(name), bucket)

    def test_compound_surnames_win_over_the_first_character(self):
        for name, surname, bucket in (("欧阳修", "欧阳", "Ou"),
                                      ("司马光", "司马", "Si"),
                                      ("诸葛孔明", "诸葛", "Zh"),
                                      ("上官婉儿", "上官", "Sh")):
            with self.subTest(name=name):
                found = zh_pinyin.extract_zh_surname(name)
                self.assertEqual(found, (surname, zh_pinyin.SURNAME_PINYIN[surname]))
                self.assertEqual(zh_pinyin.zh_surname_bucket(name), bucket)

    def test_traditional_forms_fold_to_the_same_bucket(self):
        self.assertEqual(zh_pinyin.zh_surname_bucket("張三"), "Zh")
        self.assertEqual(zh_pinyin.zh_surname_bucket("陳七"), "Ch")

    def test_unknown_surname_returns_none_and_a_single_character_fallback(self):
        self.assertIsNone(zh_pinyin.extract_zh_surname("龘某某"))
        self.assertIsNone(zh_pinyin.zh_surname_bucket("龘某某"))
        self.assertEqual(zh_pinyin.zh_fallback_initial("龘某某"), "龘")

    def test_latin_names_have_no_chinese_surname(self):
        self.assertIsNone(zh_pinyin.extract_zh_surname("Zhang Wei"))
        self.assertIsNone(zh_pinyin.zh_surname_bucket("Zhang"))
        self.assertFalse(zh_pinyin.has_cjk("Zhang"))
        self.assertTrue(zh_pinyin.has_cjk("Zhang 张"))
        self.assertTrue(zh_pinyin.is_cjk_char("张"))
        self.assertFalse(zh_pinyin.is_cjk_char("Z"))

    def test_table_is_a_real_reference_not_a_stub(self):
        self.assertGreaterEqual(len(zh_pinyin.SINGLE_SURNAMES), 500)
        self.assertGreaterEqual(len(zh_pinyin.COMPOUND_SURNAMES), 40)
        # 繁体变体是额外的一层（張/陳/黃…），只加不减。
        self.assertGreaterEqual(len(zh_pinyin.SURNAME_PINYIN),
                                len(zh_pinyin.SINGLE_SURNAMES)
                                + len(zh_pinyin.COMPOUND_SURNAMES))
        self.assertIn("張", zh_pinyin.SURNAME_PINYIN)


class ZhNaming(unittest.TestCase):
    def _target(self, author="张三", title="基于CRISPR的基因编辑技术研究", year=2024, doi=None):
        return WorkTarget(doi=doi, title=title, first_author_family=author, year=year)

    def test_chinese_author_gets_a_pinyin_folder_and_the_raw_name_in_the_file(self):
        naming = build_name(self._target())
        self.assertEqual(naming.directory, "Zh")
        self.assertEqual(naming.relative_path,
                         "Zh/张三 - 2024 - 基于CRISPR的基因编辑技术研究.pdf")

    def test_compound_surname_keeps_its_two_letters(self):
        self.assertEqual(build_name(self._target(author="欧阳修")).directory, "Ou")

    def test_unknown_surname_falls_back_to_one_character_not_two(self):
        naming = build_name(self._target(author="龘某某"))
        self.assertEqual(naming.directory, "龘")

    def test_mixed_script_title_keeps_the_chinese_folder(self):
        naming = build_name(self._target(title="Deep Learning 与基因编辑"))
        self.assertEqual(naming.directory, "Zh")

    def test_missing_year_is_still_nd_and_doi_placeholder_says_no_doi(self):
        naming = build_name(self._target(year=None),
                            template="{author} - {year} - {title} [{doi}].pdf")
        self.assertIn(" - nd - ", naming.filename)
        self.assertIn("[no-doi]", naming.filename)

    def test_english_naming_is_untouched(self):
        self.assertEqual(classify_directory("Zhang"), "Zh")
        self.assertEqual(classify_directory("O'Brien"), "OB")
        self.assertEqual(build_name(self._target(author="Zhang", title="Deep Learning",
                                                 year=2020)).relative_path,
                         "Zh/Zhang - 2020 - Deep Learning.pdf")

    def test_identifier_shaped_authors_are_still_refused(self):
        with self.assertRaises(NamingError) as caught:
            classify_directory("10.1666/0094-8373")
        self.assertEqual(caught.exception.code, "E_AUTHOR_INVALID")


# --------------------------------------------------------------------------- #
# 2. Schema v4 与迁移
# --------------------------------------------------------------------------- #
class SchemaV4(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"

    def test_fresh_store_is_v5_with_the_four_new_columns(self):
        db = Database(self.root)
        self.addCleanup(db.close)
        # Wave 45A 把 schema 抬到 v5（索引治理），字段断言仍从这里开始。
        self.assertEqual(database_module.SCHEMA_VERSION, 5)
        self.assertEqual(db._user_version(), 5)
        columns = {row[1] for row in db._conn.execute("PRAGMA table_info(works)")}
        for name in ("fingerprint", "external_ids_json", "abstract", "language"):
            self.assertIn(name, columns)
        default = next(row[4] for row in db._conn.execute("PRAGMA table_info(works)")
                       if row[1] == "external_ids_json")
        self.assertIn("{}", default)

    def test_fingerprint_index_exists(self):
        db = Database(self.root)
        self.addCleanup(db.close)
        names = {row[0] for row in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertIn("idx_works_fingerprint", names)

    @unittest.skipUnless(database_module.fts5_trigram_available(),
                         "this SQLite build has no FTS5 trigram tokenizer")
    def test_cjk_trigram_index_is_created_and_reported(self):
        db = Database(self.root)
        self.addCleanup(db.close)
        names = {row[0] for row in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertIn("works_fts_cjk", names)
        self.assertTrue(db.fts_cjk_available)
        triggers = {row[0] for row in db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
        self.assertIn("works_fts_cjk_au", triggers)

    def test_v3_store_is_backed_up_migrated_and_never_backed_up_twice(self):
        (self.root / "data").mkdir(parents=True)
        conn = sqlite3.connect(str(self.root / "data" / database_module.DB_FILENAME))
        conn.executescript(_V3_SCHEMA)
        conn.commit()
        conn.close()

        db = Database(self.root)
        self.addCleanup(db.close)
        # Wave 45A：迁移目标版本是 v5（v4 字段 + 索引治理）。
        self.assertEqual(db._user_version(), 5)
        self.assertIn("fingerprint", {row[1] for row in db._conn.execute(
            "PRAGMA table_info(works)")})
        self.assertEqual(db._conn.execute("SELECT count(*) FROM works").fetchone()[0], 1,
                         "迁移不允许丢数据")

        backups = sorted((self.root / "backups").glob("pre-v5-*.sqlite3"))
        self.assertEqual(len(backups), 1, "迁移前必须留一份 pre-v5 备份")
        check = sqlite3.connect(str(backups[0]))
        try:
            self.assertEqual(check.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(check.execute("SELECT doi FROM works").fetchall(),
                             [("10.9/legacy",)])
        finally:
            check.close()

        db.close()
        Database(self.root).close()
        self.assertEqual(len(list((self.root / "backups").glob("pre-v5-*.sqlite3"))), 1,
                         "已经是最新版的库不允许再次备份")


_V3_SCHEMA = """
CREATE TABLE libraries (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE,
 root_path TEXT NOT NULL, relocatable INTEGER NOT NULL DEFAULT 1,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE works (id INTEGER PRIMARY KEY AUTOINCREMENT, doi TEXT UNIQUE, isbn TEXT,
 kind TEXT NOT NULL, edition TEXT, title TEXT, first_author_family TEXT,
 bib_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE files (id INTEGER PRIMARY KEY AUTOINCREMENT, library_id TEXT NOT NULL,
 rel_path TEXT NOT NULL, size_bytes INTEGER NOT NULL, sha256 TEXT,
 tech_state TEXT NOT NULL DEFAULT 'UNKNOWN', validator_version TEXT, validated_at TEXT,
 mtime_ns INTEGER, UNIQUE (library_id, rel_path));
CREATE TABLE work_files (id INTEGER PRIMARY KEY AUTOINCREMENT, work_id INTEGER NOT NULL,
 file_id INTEGER NOT NULL, library_id TEXT NOT NULL, is_primary INTEGER NOT NULL DEFAULT 0,
 status TEXT NOT NULL DEFAULT 'LINKED', UNIQUE (work_id, file_id));
CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, library_id TEXT NOT NULL,
 kind TEXT NOT NULL, stage TEXT NOT NULL, state TEXT NOT NULL,
 retry_count INTEGER NOT NULL DEFAULT 0, last_error_code TEXT, recovery_point TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE job_items (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL,
 doi_key TEXT NOT NULL, source TEXT, stage TEXT NOT NULL DEFAULT 'QUEUED', state TEXT NOT NULL,
 attempts INTEGER NOT NULL DEFAULT 0, error_code TEXT, updated_at TEXT NOT NULL,
 UNIQUE (job_id, doi_key));
CREATE TABLE identity_evidence (id INTEGER PRIMARY KEY AUTOINCREMENT, work_id INTEGER,
 method TEXT NOT NULL, evidence_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL);
CREATE TABLE validation_cache (sha256 TEXT NOT NULL, validator_version TEXT NOT NULL,
 status TEXT NOT NULL, page_count INTEGER NOT NULL, has_text_layer INTEGER NOT NULL,
 is_image_scan INTEGER NOT NULL, anomalies_json TEXT NOT NULL, metadata_json TEXT NOT NULL,
 text_sample TEXT NOT NULL, checked_at TEXT NOT NULL,
 PRIMARY KEY (sha256, validator_version));
PRAGMA user_version = 3;
INSERT INTO libraries VALUES ('lib-a', 'A', 'X:/lib', 1, '2020', '2020');
INSERT INTO works (doi, kind, title, first_author_family, bib_json, created_at, updated_at)
 VALUES ('10.9/legacy', 'ARTICLE', 'Legacy Paper', 'Old', '{"year":1999}', '2020', '2020');
INSERT INTO files (library_id, rel_path, size_bytes, sha256, mtime_ns)
 VALUES ('lib-a', 'old/legacy.pdf', 5, 'x', 1);
"""


# --------------------------------------------------------------------------- #
# 3. 中文索引与混合搜索
# --------------------------------------------------------------------------- #
class CjkIndex(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"
        self.db = Database(self.root)
        self.addCleanup(self.db.close)

    def _match(self, query):
        return sorted(row[0] for row in self.db._conn.execute(
            "SELECT rowid FROM works_fts_cjk WHERE works_fts_cjk MATCH ?", (query,)))

    @unittest.skipUnless(database_module.fts5_trigram_available(),
                         "this SQLite build has no FTS5 trigram tokenizer")
    def test_trigram_matches_inside_a_chinese_phrase(self):
        work_id = self.db.upsert_work(
            title="基于CRISPR的基因编辑技术研究", first_author_family="张三", year=2024,
            external_ids={"cnki_id": "CNKI123"}, abstract="作物育种中的基因编辑")
        self.assertEqual(self._match('"基因编辑"'), [work_id])
        self.assertEqual(self._match('"基因编辑技术"'), [work_id], "trigram 要求至少 3 个字")
        self.assertEqual(self._match('"作物育种"'), [work_id], "摘要也必须是可搜索面")
        self.assertEqual(self._match('"蛋白纯化"'), [], "不相关的中文短语不得命中")

    @unittest.skipUnless(database_module.fts5_trigram_available(),
                         "this SQLite build has no FTS5 trigram tokenizer")
    def test_english_index_keeps_working_alongside(self):
        work_id = self.db.upsert_work(doi="10.1/alpha", title="Deep Learning",
                                      first_author_family="Zhang", year=2020)
        self.assertEqual(sorted(row[0] for row in self.db._conn.execute(
            "SELECT rowid FROM works_fts WHERE works_fts MATCH ?", ('"learning"*',))),
            [work_id])

    def test_rebuild_covers_both_indexes(self):
        chinese = self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三",
                                      year=2024)
        english = self.db.upsert_work(doi="10.1/alpha", title="Deep Learning",
                                      first_author_family="Zhang", year=2020)
        self.db._conn.execute("DELETE FROM works_fts")
        if self.db.fts_cjk_available:
            self.db._conn.execute("DELETE FROM works_fts_cjk")
        self.assertEqual(self.db.rebuild_fts(), 2)
        self.assertEqual(sorted(row[0] for row in self.db._conn.execute(
            "SELECT rowid FROM works_fts WHERE works_fts MATCH ?", ('"learning"*',))),
            [english])
        if self.db.fts_cjk_available:
            self.assertEqual(sorted(row[0] for row in self.db._conn.execute(
                "SELECT rowid FROM works_fts_cjk WHERE works_fts_cjk MATCH ?",
                ('"基因编辑"',))), [chinese])


class HybridSearch(unittest.TestCase):
    """``/works`` 的中文查询：≥3 字走 trigram，1–2 字回 LIKE，摘要与标识可搜。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"
        (self.root / "lib").mkdir(parents=True)
        clear_portable_cache()
        self.addCleanup(clear_portable_cache)
        db = Database(self.root)
        db.register_library("lib-a", "A", str(self.root / "lib"))
        self.chinese = db.upsert_work(
            title="基于CRISPR的基因编辑技术研究", first_author_family="张三", year=2024,
            external_ids={"cnki_id": "CNKI123"},
            abstract="本文综述了基因编辑在作物育种中的应用。", language="zh")
        file_id = db.upsert_file(library_id="lib-a",
                                 rel_path="Zh/张三 - 2024 - 基于CRISPR的基因编辑技术研究.pdf",
                                 size_bytes=4, sha256="c" * 64)
        db.link_work_file(self.chinese, file_id, "lib-a")
        self.english = db.upsert_work(doi="10.1/alpha", title="Deep Learning",
                                      first_author_family="Zhang", year=2020)
        english_file = db.upsert_file(library_id="lib-a", rel_path="Zh/alpha.pdf",
                                      size_bytes=4, sha256="d" * 64)
        db.link_work_file(self.english, english_file, "lib-a")
        db.close()

    def _payload(self, query, limit=10, offset=0):
        payload = library_api._works_payload(self.root, "lib-a", query.casefold(),
                                             "all", limit, offset)
        self.assertIsNotNone(payload)
        return payload

    def test_three_or_more_chinese_characters_use_the_trigram_index(self):
        if not database_module.fts5_trigram_available():
            self.skipTest("this SQLite build has no FTS5 trigram tokenizer")
        payload = self._payload("基因编辑")
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["work_id"], self.chinese)

    def test_one_or_two_characters_fall_back_to_like(self):
        for needle in ("基因", "张"):
            with self.subTest(needle=needle):
                payload = self._payload(needle)
                self.assertEqual(payload["total"], 1, needle)
                self.assertEqual(payload["items"][0]["work_id"], self.chinese)

    def test_abstract_and_external_ids_are_searchable(self):
        for needle in ("作物育种", "CNKI123"):
            with self.subTest(needle=needle):
                payload = self._payload(needle)
                self.assertEqual(payload["total"], 1, needle)
                self.assertEqual(payload["items"][0]["work_id"], self.chinese)

    def test_english_queries_are_unchanged(self):
        self.assertEqual(self._payload("deep")["total"], 1)
        self.assertEqual(self._payload("10.1/alpha")["total"], 1)
        self.assertEqual(self._payload("nothing-here")["total"], 0)

    def test_payload_carries_identity_abstract_and_language(self):
        item = self._payload("基因编辑")["items"][0]
        self.assertEqual(item["external_ids"], {"cnki_id": "CNKI123"})
        self.assertIn("作物育种", item["abstract"])
        self.assertEqual(item["language"], "zh")
        self.assertTrue(item["fingerprint"].startswith("fp:"))

    def test_cjk_helpers_agree_on_what_counts_as_chinese(self):
        self.assertTrue(library_api._has_cjk("基因"))
        self.assertFalse(library_api._has_cjk("gene"))
        self.assertTrue(library_api._trigram_eligible("基因编辑"))
        self.assertFalse(library_api._trigram_eligible("基因"))


# --------------------------------------------------------------------------- #
# 4. CJK 元数据守卫与 CNKI 采纳
# --------------------------------------------------------------------------- #
class CjkGuard(unittest.TestCase):
    def test_titles_are_compared_by_overlapping_bigrams(self):
        self.assertEqual(metadata_guard.title_overlap("基于CRISPR的基因编辑技术研究",
                                                      "基于CRISPR的基因编辑技术研究"), 1.0)
        self.assertLess(metadata_guard.title_overlap("基于CRISPR的基因编辑技术研究",
                                                     "水稻高产栽培技术研究"), 0.5)
        self.assertIn("基因", metadata_guard.title_tokens("基因编辑技术"))
        self.assertIn("crispr", metadata_guard.title_tokens("基于CRISPR的基因编辑"))

    def test_surnames_are_compared_across_scripts(self):
        self.assertTrue(metadata_guard.author_matches("张三", "Zhang Wei"))
        self.assertTrue(metadata_guard.author_matches("Zhang", "张三"))
        self.assertFalse(metadata_guard.author_matches("张三", "Li Si"))
        self.assertTrue(metadata_guard.author_matches("张三", "张"))
        self.assertIsNone(metadata_guard.author_matches("龘某某", "Zhang"),
                          "未知姓氏只能判不了，不能判成不匹配")

    def test_a_wrong_bibliography_is_flagged(self):
        verdict = metadata_guard.check(
            metadata_guard.Record(author="李四", year=2019, title="城市化进程中的土地制度变迁研究"),
            metadata_guard.Record(author="张三", year=2024,
                                  title="基于CRISPR的基因编辑技术研究"))
        self.assertEqual(verdict.code, metadata_guard.CODE)
        self.assertTrue(verdict.mismatch)
        self.assertIs(verdict.author_match, False)

    def test_the_same_paper_passes_without_noise(self):
        verdict = metadata_guard.check(
            metadata_guard.Record(author="张三", year=2024,
                                  title="基于CRISPR的基因编辑技术研究"),
            metadata_guard.Record(author="Zhang", year=2024,
                                  title="基于CRISPR的基因编辑技术研究"))
        self.assertFalse(verdict.mismatch, verdict.detail())

    def test_a_chinese_file_name_is_parsed_into_a_record(self):
        record = metadata_guard.from_filename(
            "Zh/张三 - 2024 - 基于CRISPR的基因编辑技术研究.pdf")
        self.assertEqual(record.author, "张三")
        self.assertEqual(record.year, 2024)
        self.assertEqual(record.title, "基于CRISPR的基因编辑技术研究")


class CnkiAdoption(unittest.TestCase):
    def test_author_year_title_and_title_author_are_both_understood(self):
        for text, expected in (
            ("张三 - 2024 - 基于CRISPR的基因编辑技术研究",
             ("张三", 2024, "基于CRISPR的基因编辑技术研究")),
            ("张三_2024_基于CRISPR的基因编辑技术研究",
             ("张三", 2024, "基于CRISPR的基因编辑技术研究")),
            ("基于CRISPR的基因编辑技术研究_张三", ("张三", None,
                                                   "基于CRISPR的基因编辑技术研究")),
        ):
            with self.subTest(text=text):
                parsed = parse_filename_identity(text)
                self.assertTrue(parsed["matched"])
                self.assertEqual((parsed["first_author_family"], parsed["year"],
                                  parsed["title"]), expected)

    def test_a_review_suffix_is_not_mistaken_for_an_author(self):
        self.assertFalse(parse_filename_identity("水稻研究综述_综述")["matched"])

    def test_an_english_file_name_is_unaffected(self):
        parsed = parse_filename_identity("Zhang_-_2020_-_Deep_Learning")
        self.assertTrue(parsed["matched"])
        self.assertEqual(parsed["first_author_family"], "Zhang")
        self.assertEqual(parsed["year"], 2020)

    def test_front_matter_yields_cstr_and_article_number(self):
        ids = external_ids_from_front_text(
            "文章编号: 0578-1752(2024)03-0001-10\nCSTR: 32123.14.2024.0301")
        self.assertEqual(ids["article_no"], "0578-1752(2024)03-0001-10")
        self.assertEqual(ids["cstr"], "32123.14.2024.0301")

    def test_a_doi_still_wins_and_lands_in_its_own_namespace(self):
        ids = external_ids_from_front_text("doi: 10.1016/j.gep.2020.119064")
        self.assertEqual(ids, {"doi": "10.1016/j.gep.2020.119064"})

    def test_identity_carries_the_external_ids_into_bib(self):
        identity = Identity(first_author_family="张三", title="基因编辑",
                            year=2024, doi=None,
                            external_ids={"cstr": "32123.14.2024.0301"})
        self.assertEqual(identity.bib()["external_ids"],
                         {"cstr": "32123.14.2024.0301"})


class CjkIdentityGate(unittest.TestCase):
    """身份闸门也要能读懂中文——否则配对成功，落库却永远是 NEED_REVIEW。"""

    def test_bigrams_measure_a_line_broken_chinese_title(self):
        score = cjk_title_similarity("基于CRISPR的基因编辑技术研究",
                                     "基于CRISPR的基因编辑 技术研究")
        self.assertGreaterEqual(score, TITLE_MATCH_THRESHOLD)
        self.assertLess(cjk_title_similarity("基于CRISPR的基因编辑技术研究",
                                             "水稻高产栽培技术研究"), TITLE_MATCH_THRESHOLD)
        self.assertIsNone(cjk_title_similarity("Deep Learning", "Deep Learning"))

    def test_gate_verifies_a_chinese_pdf_whose_title_wraps(self):
        target = WorkTarget(doi=None, title="基于CRISPR的基因编辑技术研究",
                            first_author_family="张三", year=2024)
        result = classify_identity({}, "基于CRISPR的基因编辑\n技术研究\n张三\n2024\n正文",
                                   target)
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")
        self.assertGreaterEqual(result.evidence["fields"]["title_similarity"],
                                TITLE_MATCH_THRESHOLD)
        self.assertIsNotNone(result.evidence["fields"]["title_similarity_cjk"])

    def test_unrelated_chinese_title_stays_unverified(self):
        target = WorkTarget(doi=None, title="基于CRISPR的基因编辑技术研究",
                            first_author_family="张三", year=2024)
        result = classify_identity({}, "城市化进程中的土地制度变迁\n李四\n2019", target)
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE")

    def test_english_evidence_keeps_its_old_shape(self):
        target = WorkTarget(doi="10.1/alpha", title="Deep Learning",
                            first_author_family="Zhang", year=2020)
        result = classify_identity({}, "Deep Learning\nZhang Wei\n2020", target)
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")
        self.assertIsNone(result.evidence["fields"]["title_similarity_cjk"])


# --------------------------------------------------------------------------- #
# 5. 非 DOI 作品贯通
# --------------------------------------------------------------------------- #
class NonDoiIdentity(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"
        self.db = Database(self.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(Path(self._tmp.name) / "lib"))

    def test_a_work_key_covers_every_identity_shape(self):
        self.assertEqual(archiver.work_key_of(doi="10.1/ABC"), "10.1/abc")
        self.assertEqual(archiver.work_key_of(external_ids={"cnki_id": "CNKI123"}),
                         "cnki:CNKI123")
        self.assertEqual(archiver.work_key_of(external_ids={"cstr": "32123.14"}),
                         "cstr:32123.14")
        fingerprint = archiver.work_key_of(title="基因编辑", first_author_family="张三",
                                          year=2024)
        self.assertTrue(fingerprint.startswith("fp:"))
        self.assertIsNone(archiver.work_key_of(title=None))

    def test_the_same_chinese_work_is_inserted_once(self):
        first = self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三",
                                    year=2024)
        again = self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三",
                                    year=2024)
        self.assertEqual(first, again)
        self.assertEqual(self.db._conn.execute("SELECT count(*) FROM works").fetchone()[0], 1)

    def test_external_ids_identify_a_doi_less_work(self):
        work = self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三",
                                   year=2024, external_ids={"cnki_id": "CNKI123"})
        self.assertEqual(self.db.get_work_by_key("cnki:CNKI123")["id"], work)
        self.assertEqual(self.db.get_work_by_doi("CNKI123"), None,
                         "get_work_by_doi 只回答真 DOI")
        self.assertEqual(self.db.get_work_by_key("cstr:32123.14"), None)

    def test_a_later_pass_merges_ids_and_never_erases_one(self):
        work = self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三",
                                   year=2024, external_ids={"cnki_id": "CNKI123"})
        # 第二遍只知道 CSTR：身份靠 fingerprint 落到同一行（title+作者+年份相同）。
        self.assertEqual(self.db.upsert_work(
            title="基因编辑技术研究", first_author_family="张三", year=2024,
            external_ids={"cstr": "32123.14"}), work)
        row = self.db.get_work_by_key("cnki:CNKI123")
        self.assertEqual(json.loads(row["external_ids_json"]),
                         {"cnki_id": "CNKI123", "cstr": "32123.14"})

    def test_fingerprint_survives_a_blank_update(self):
        work = self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三",
                                   year=2024, abstract="摘要", language="zh")
        row = self.db.get_work_by_key(
            database_module.compute_work_fingerprint(title="基因编辑技术研究",
                                                     first_author_family="张三", year=2024))
        self.assertEqual(row["id"], work)
        self.assertEqual(row["abstract"], "摘要")
        self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三", year=2024)
        row = self.db.get_work_by_key("fp:" + row["fingerprint"].split(":", 1)[1])
        self.assertEqual(row["abstract"], "摘要", "空值不允许清掉已有摘要")
        self.assertEqual(row["language"], "zh")

    def test_job_listing_joins_a_namespaced_key_to_its_work(self):
        self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三", year=2024,
                            external_ids={"cnki_id": "CNKI123"}, language="zh")
        job = self.db.create_job("lib-a", "download")
        self.db.add_job_item(job, "cnki:CNKI123", "discovery")
        rows = self.db.list_unresolved_job_items(job_id=job)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "基因编辑技术研究")
        self.assertEqual(rows[0]["language"], "zh")
        self.assertIn("CNKI123", rows[0]["external_ids_json"])


class NonDoiManifest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.db = Database(self.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.base / "lib"))

    def test_unresolved_items_carry_work_key_and_landing_hint(self):
        work = self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三",
                                   year=2024, external_ids={"cnki_id": "CNKI123"},
                                   bib={"cnki_url": "https://kns.cnki.net/kcms/detail?x=1"})
        job = self.db.create_job("lib-a", "download")
        self.db.add_job_item(job, "cnki:CNKI123", "discovery")
        item = collect_unresolved(self.db, job)["items"][0]
        self.assertIsNone(item["doi"])
        self.assertEqual(item["work_key"], "cnki:CNKI123")
        self.assertEqual(item["external_ids"], {"cnki_id": "CNKI123"})
        self.assertEqual(item["publisher_hint"], "cnki")
        self.assertIn("cnki.net", item["landing_url"])
        self.assertEqual(item["suggested_filename"], "cnki__cnki123.pdf")
        self.assertEqual(item["year"], 2024)
        self.assertEqual(work, self.db.get_work_by_key("cnki:CNKI123")["id"])

    def test_publisher_hint_falls_back_from_ids_to_url(self):
        self.assertEqual(publisher_hint_for(doi=None,
                                            external_ids={"wanfang_id": "WF1"}), "wanfang")
        self.assertEqual(publisher_hint_for(doi=None, external_ids={},
                                            landing_url="https://www.cqvip.com/x"), "vip")
        self.assertEqual(publisher_hint_for(doi="10.1038/nature12373",
                                            external_ids={"cnki_id": "X"}), "nature")
        self.assertEqual(publisher_hint_for(doi=None, external_ids={}), "unknown")

    def test_manifest_round_trips_every_non_doi_field(self):
        self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三", year=2024,
                            external_ids={"cnki_id": "CNKI123"})
        job = self.db.create_job("lib-a", "download")
        self.db.add_job_item(job, "cnki:CNKI123", "discovery")
        out = self.base / "unresolved.json"
        report = export_unresolved_manifest(self.db, job, out)
        self.assertEqual(report["unresolved_count"], 1)
        payload = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], MANIFEST_SCHEMA)
        item = payload["items"][0]
        for key in ("work_key", "external_ids", "suggested_filename", "publisher_hint",
                    "landing_url"):
            self.assertIn(key, item)
        self.assertEqual(item["work_key"], "cnki:CNKI123")

    def test_staging_names_are_reversible_and_stable(self):
        self.assertEqual(work_key_filename("fp:abc123"), "fp__abc123.pdf")
        self.assertEqual(work_key_filename("CSTR:32123.14.AB"), "cstr__32123.14.ab.pdf")
        self.assertEqual(suggested_staging_filename("10.1016/J.GEP.2020"),
                         "10.1016__j.gep.2020.pdf")
        self.assertIn("fp:", WORK_KEY_PREFIXES)

    def test_an_archived_non_doi_work_drops_out_of_the_manifest(self):
        work = self.db.upsert_work(title="基因编辑技术研究", first_author_family="张三",
                                   year=2024, external_ids={"cnki_id": "CNKI123"})
        library = self.base / "lib"
        library.mkdir(exist_ok=True)
        target = library / "Zh" / "张三 - 2024 - 基因编辑技术研究.pdf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"%PDF-1.4\nbody\n%%EOF\n")
        file_id = self.db.upsert_file(library_id="lib-a",
                                      rel_path="Zh/张三 - 2024 - 基因编辑技术研究.pdf",
                                      size_bytes=target.stat().st_size, sha256="e" * 64)
        self.db.link_work_file(work, file_id, "lib-a")
        job = self.db.create_job("lib-a", "download")
        item_id = self.db.add_job_item(job, "cnki:CNKI123", "discovery")
        self.db.update_item_stage(item_id, "SUCCESS", state="SUCCESS", verified=True)
        collected = collect_unresolved(self.db, job)
        self.assertEqual(collected["unresolved_count"], 0)
        self.assertEqual(collected["success_rows"], 1)


@unittest.skipUnless(pymupdf is not None, "pymupdf extra is not installed")
class Stage3NonDoiBridge(unittest.TestCase):
    """无 DOI 文献也必须能经 Stage-3 入口桥落库，且重复导入不产生第二行。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.root = self.base / "portable"
        self.library = self.base / "lib"
        self.library.mkdir()
        self.staging = self.base / "staging"
        self.staging.mkdir()
        self.db = Database(self.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-a", "A", str(self.library))

    def _works_count(self):
        return self.db._conn.execute("SELECT count(*) FROM works").fetchone()[0]

    def test_cnki_keyed_item_is_claimed_by_its_suggested_filename(self):
        work = self.db.upsert_work(title="基于CRISPR的基因编辑技术研究",
                                   first_author_family="张三", year=2024,
                                   external_ids={"cnki_id": "CNKI123"},
                                   abstract="综述", language="zh")
        job = self.db.create_job("lib-a", "download")
        self.db.add_job_item(job, "cnki:CNKI123", "discovery")
        make_pdf(self.staging / "cnki__CNKI123.pdf",
                 ["基于CRISPR的基因编辑技术研究", "张三  李四", "中国农业科学 2024"])

        result = archiver.import_manual_directory(self.db, self.staging, "lib-a", job_id=job)
        entry = result["items"][0]
        self.assertEqual(entry["status"], "SUCCESS", entry)
        self.assertEqual(entry["matched_by"], "filename")
        self.assertIsNone(entry["doi"])
        self.assertEqual(entry["work_key"], "cnki:CNKI123")
        self.assertEqual(entry["rel_path"],
                         "Zh/张三 - 2024 - 基于CRISPR的基因编辑技术研究.pdf")
        self.assertEqual(self._works_count(), 1)
        row = self.db.get_work_by_key("cnki:CNKI123")
        self.assertEqual(row["id"], work)
        self.assertEqual(row["abstract"], "综述", "归档不得抹掉已有摘要")
        self.assertEqual(json.loads(row["external_ids_json"]), {"cnki_id": "CNKI123"})

    def test_a_second_import_is_already_archived_and_adds_no_work_row(self):
        self.db.upsert_work(title="基于CRISPR的基因编辑技术研究",
                            first_author_family="张三", year=2024,
                            external_ids={"cnki_id": "CNKI123"})
        job = self.db.create_job("lib-a", "download")
        self.db.add_job_item(job, "cnki:CNKI123", "discovery")
        make_pdf(self.staging / "cnki__CNKI123.pdf",
                 ["基于CRISPR的基因编辑技术研究", "张三", "2024"])
        archiver.import_manual_directory(self.db, self.staging, "lib-a", job_id=job)

        make_pdf(self.staging / "downloaded (2).pdf",
                 ["基于CRISPR的基因编辑技术研究", "张三  李四", "中国农业科学 2024"])
        result = archiver.import_manual_directory(self.db, self.staging, "lib-a", job_id=job)
        statuses = {item["file"]: item["status"] for item in result["items"]}
        self.assertEqual(statuses["downloaded (2).pdf"], "ALREADY_ARCHIVED")
        self.assertEqual(self._works_count(), 1, "同一篇不得因为重导多出一行 works")

    def test_composite_evidence_claims_a_wrapped_chinese_title(self):
        self.db.upsert_work(title="基于CRISPR的基因编辑技术研究",
                            first_author_family="张三", year=2024)
        make_pdf(self.staging / "scan_0001.pdf",
                 ["基于CRISPR的基因编辑", "技术研究", "张三  李四", "中国农业科学 2024"])
        result = archiver.import_manual_directory(self.db, self.staging, "lib-a")
        entry = result["items"][0]
        self.assertEqual(entry["status"], "SUCCESS", entry)
        self.assertIn(entry["matched_by"], ("composite_evidence", "cjk_composite"))
        self.assertTrue(entry["work_key"].startswith("fp:"))
        self.assertEqual(self._works_count(), 1, "指纹身份必须命中已有的那一行")

    def test_a_manifest_round_trip_matches_the_same_work(self):
        self.db.upsert_work(title="基于CRISPR的基因编辑技术研究",
                            first_author_family="张三", year=2024,
                            external_ids={"cnki_id": "CNKI123"})
        job = self.db.create_job("lib-a", "download")
        self.db.add_job_item(job, "cnki:CNKI123", "discovery")
        manifest = self.base / "manifest.json"
        export_unresolved_manifest(self.db, job, manifest)
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        filename = payload["items"][0]["suggested_filename"]

        make_pdf(self.staging / filename,
                 ["基于CRISPR的基因编辑技术研究", "张三", "2024"])
        result = archiver.import_manual_directory(self.db, self.staging, "lib-a",
                                                  manifest_path=manifest)
        entry = result["items"][0]
        self.assertEqual(entry["status"], "SUCCESS", entry)
        self.assertEqual(entry["matched_by"], "filename")
        self.assertEqual(entry["work_key"], "cnki:CNKI123")
        self.assertEqual(entry["job_item_id"], 1)
        self.assertEqual(self._works_count(), 1)

    def test_a_manifest_with_the_wrong_schema_is_still_refused(self):
        bad = self.base / "bad.json"
        bad.write_text(json.dumps({"schema": "nope", "items": []}), encoding="utf-8")
        with self.assertRaises(ArchiveError) as caught:
            archiver.import_manual_directory(self.db, self.staging, "lib-a",
                                             manifest_path=bad)
        self.assertEqual(caught.exception.code, "E_MANIFEST_SCHEMA")

    def test_archive_verified_reuses_the_row_for_a_repeated_external_id(self):
        self.db.upsert_work(title="基于CRISPR的基因编辑技术研究",
                            first_author_family="张三", year=2024,
                            external_ids={"cnki_id": "CNKI123"})
        target = WorkTarget(doi=None, title="基于CRISPR的基因编辑技术研究",
                            first_author_family="张三", year=2024)
        pdf = make_pdf(self.base / "dup.pdf",
                       ["基于CRISPR的基因编辑技术研究", "张三", "2024"])
        outcome = validate_candidate(pdf, target)
        self.assertEqual(outcome.decision, "VERIFIED", outcome.as_dict())
        result = archiver.archive_verified(self.db, pdf, outcome, target, "lib-a",
                                           bib={"external_ids": {"cnki_id": "CNKI123"}})
        self.assertEqual(result["work_key"], "cnki:CNKI123")
        self.assertEqual(self._works_count(), 1)
        self.assertEqual(len(self.db.list_work_files(work_id=result["work_id"],
                                                     library_id="lib-a")), 1)


# --------------------------------------------------------------------------- #
# 6. 详情面板
# --------------------------------------------------------------------------- #
class DetailUiContract(unittest.TestCase):
    """源码级契约：徽章与摘要必须真的接在数据上，而不是只存在于类型里。"""

    def test_the_api_type_carries_the_new_fields(self):
        text = read_types(REPO / "ui" / "src" / "types.ts")
        for field in ("external_ids?", "abstract?", "language?", "fingerprint?"):
            self.assertIn(field, text, field)

    def test_the_detail_panel_renders_badges_and_a_folded_abstract(self):
        text = read_page_source(REPO / "ui" / "src" / "pages" / "LibraryPage.tsx")
        self.assertIn("externalIdEntries", text)
        self.assertIn("EXTERNAL_ID_LABELS", text)
        self.assertIn('className="id-badges"', text)
        self.assertIn("<details className=\"abstract\">", text)
        self.assertIn("selected.abstract", text)
        self.assertIn("selected.language", text)

    def test_every_badge_key_has_a_label(self):
        text = read_page_source(REPO / "ui" / "src" / "pages" / "LibraryPage.tsx")
        for key in ("cstr:", "cnki_id:", "wanfang_id:", "vip_id:", "arxiv:", "pmid:"):
            self.assertIn(key, text, key)

    def test_translations_exist_for_every_new_label(self):
        text = _read(REPO / "ui" / "src" / "i18n" / "en.ts")
        for key in ("标识", "摘要", "语言", "中文", "英文", "万方", "维普"):
            self.assertIn('"%s":' % key, text, key)

    def test_the_stylesheet_styles_both_additions(self):
        text = _read(REPO / "ui" / "src" / "styles" / "library.css")
        for selector in (".id-badges", ".id-badge", ".abstract", ".abstract > summary"):
            self.assertIn(selector, text, selector)


if __name__ == "__main__":
    unittest.main()
