"""V3.3 Wave 18：反向缺 PDF 闭环、DiscoverPage 面板、HelpPage 指南。

五组契约，每组守一条边界：

1. **只读扫描**：合成 Zotero 10 库里的每一条子附件都被正确归类——``storage:``
   命中磁盘 / ``attachments:`` 相对链接命中 baseAttachmentPath / 绝对路径链接 /
   无附件 / 断链 / 已删条目 / 已删子附件；原库与 ``prefs.js`` 字节零变化，
   临时快照零残留；
2. **分类过滤**：``collection_key`` 精确收窄，不误伤、不放大；
3. **回流协议**：扫描结果转成 **严格** 的 ``lm.candidates.v1``（Wave 16 的
   ``parse_candidates_payload`` 一个都不拒），中文无 DOI 与 ``extra`` 里的
   ``CSTR:`` / ``CNKI:`` 都要被认出来；
4. **HTTP 闭环**：三个端点端到端写入 Litman 库——幂等去重、不写 ``SUCCESS``、
   严守 ADR-0002/0003（导入只写元数据与一个 QUEUED 任务）；
5. **不与真实环境耦合**：全程离线合成，仓库文件里没有任何个人路径片段，
   前端 ``DiscoverPage`` / ``HelpPage`` 的锚点与文案契约都在。

``FILES`` 里每一个文件都必须能通过 :class:`NoPersonalPaths`——这是本波对
「文档/源码不得泄露开发机路径」的唯一机械保证。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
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

# Wave 45B 把 ui/src/types.ts 拆成 types/ 下五个域模块、原路径只留 barrel。
# 旧断言查的是「UI 从 ./types 导入的那个模块」而不是「types.ts 这一个文件」，
# 所以读取时要把 re-export 内联（与编译器同形），断言本身一个字不用改。
from tests.types_source import read_types  # noqa: E402
# Wave 50B-2 把 DiscoverPage.tsx 拆进 pages/discover/，读页面要按编译器同形内联。
from tests.ui_source import read_page_source  # noqa: E402

from litman import cli  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.discovery.candidates import parse_candidates_payload  # noqa: E402
from litman.integrations import zotero as zotero_module  # noqa: E402
from litman.integrations.zotero import (  # noqa: E402
    MAX_MISSING_ITEMS,
    MISSING_BROKEN_LINK,
    MISSING_NO_PDF,
    MISSING_PDF_SOURCE,
    ZoteroError,
    ZoteroService,
    ZoteroStatus,
    missing_items_to_candidates_payload,
    read_zotero_collections,
    scan_missing_pdfs,
)
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.server.app import create_app  # noqa: E402

#: 与 Wave 17 同一条规矩：个人路径一律片段拼接，连单个关键词都拼不出来。
LEAK_PATTERNS = (
    "C:" + "\\" + "Users" + "\\" + "Me" + "teor",
    "C:/" + "Users" + "/" + "Me" + "teor",
    "E:" + "\\" + "Soft" + "wares",
    "F:" + "\\" + "Papers" + "Back",
    "D:" + "\\" + "Apps" + "\\" + "Zot" + "ero",
    "__" + "Matters" + "__",
)

UI = REPO / "ui" / "src"


# --------------------------------------------------------------------------- #
# 夹具：一个「像 Zotero 10」的库，四条正常、五条该被报出来
# --------------------------------------------------------------------------- #
_ZOTERO_SCHEMA = """
CREATE TABLE itemTypes (itemTypeID INTEGER PRIMARY KEY, typeName TEXT);
CREATE TABLE items (itemID INTEGER PRIMARY KEY, itemTypeID INTEGER, key TEXT);
CREATE TABLE fields (fieldID INTEGER PRIMARY KEY, fieldName TEXT);
CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT);
CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
CREATE TABLE creators (creatorID INTEGER PRIMARY KEY, firstName TEXT, lastName TEXT,
                       fieldMode INTEGER);
CREATE TABLE itemCreators (itemID INTEGER, creatorID INTEGER, creatorTypeID INTEGER,
                           orderIndex INTEGER);
CREATE TABLE collections (collectionID INTEGER PRIMARY KEY, collectionName TEXT,
                          parentCollectionID INTEGER, key TEXT);
CREATE TABLE collectionItems (collectionID INTEGER, itemID INTEGER, orderIndex INTEGER);
CREATE TABLE deletedItems (itemID INTEGER PRIMARY KEY);
CREATE TABLE itemAttachments (itemID INTEGER, parentItemID INTEGER, linkMode INTEGER,
                              contentType TEXT, path TEXT);
CREATE TABLE itemNotes (itemID INTEGER, parentItemID INTEGER);
"""

#: 条目 → (itemID, key, itemTypeID, 说明)
#:   1 正常 storage: PDF            → 有稿，跳过
#:   2 中文无附件（CNKI）           → no_pdf
#:   3 storage: 文件丢失            → broken_link
#:   4 attachments: 相对链接，存在   → 有稿，跳过
#:   5 绝对路径链接，文件不存在      → broken_link
#:   6 已删条目                     → 不出现
#:   7 子附件已删（实际无 PDF）      → no_pdf
#:   8 绝对路径链接，存在            → 有稿，跳过
#:   9 专著，无附件（CSTR）          → no_pdf
TITLE_OK = "A paper whose PDF is already here"
TITLE_CN = "无附件的中国农业科学论文"
TITLE_BROKEN_STORAGE = "Storage attachment lost"
TITLE_RELATIVE = "Relative linked file that exists"
TITLE_BROKEN_ABSOLUTE = "Absolute link pointing nowhere"
TITLE_DELETED = "Deleted item must stay invisible"
TITLE_DELETED_CHILD = "Only attachment was deleted"
TITLE_ABSOLUTE_OK = "Absolute link that resolves"
TITLE_BOOK = "一部没有电子附件的中文专著"

DOI_OK = "10.1000/j.abc"
DOI_BROKEN = "10.1016/j.cropro.2019.104912"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Library:
    """合成库的句柄：路径、附件 key 与「期望路径」一次算好，供断言复用。"""

    def __init__(self, root: Path) -> None:
        self.data_dir = root
        self.db_path = root / "zotero.sqlite"
        self.base = root / "linked-base"
        self.storage = root / "storage"
        self.absolute_ok = root / "elsewhere" / "abs-ok.pdf"
        self.absolute_missing = root / "elsewhere" / "abs-gone.pdf"
        self.rel_path = self.base / "papers" / "rel.pdf"
        self.expected_storage_ok = self.storage / "ATTA0001" / "ok.pdf"
        self.expected_storage_gone = self.storage / "ATTA0002" / "gone.pdf"
        self.expected_storage_deleted = self.storage / "ATTA0005" / "deleted.pdf"


def make_library(root: Path) -> tuple:
    """建库并返回 ``(Library, 保持打开的写连接)``——连接不关，WAL 里就有未
    checkpoint 的行，正好验证「快照必须连 WAL 一起复制」。"""
    lib = Library(root)
    lib.db_path.parent.mkdir(parents=True, exist_ok=True)
    for path in (lib.expected_storage_ok, lib.rel_path, lib.absolute_ok):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4\n")

    conn = sqlite3.connect(str(lib.db_path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.executescript(_ZOTERO_SCHEMA)
    conn.executemany("INSERT INTO itemTypes VALUES (?, ?)", [
        (1, "journalArticle"), (2, "attachment"), (3, "note"), (4, "book"),
        (5, "annotation"),
    ])
    fields = ["title", "DOI", "date", "extra", "publicationTitle", "bookTitle",
              "abstractNote", "url"]
    conn.executemany("INSERT INTO fields VALUES (?, ?)",
                     [(index + 1, name) for index, name in enumerate(fields)])

    conn.executemany("INSERT INTO items VALUES (?, ?, ?)", [
        (1, 1, "ITEM0001"), (2, 1, "ITEM0002"), (3, 1, "ITEM0003"),
        (4, 1, "ITEM0004"), (5, 1, "ITEM0005"), (6, 1, "ITEM0006"),
        (7, 1, "ITEM0007"), (8, 1, "ITEM0008"), (9, 4, "ITEM0009"),
        (101, 2, "ATTA0001"), (102, 2, "ATTA0002"), (103, 2, "ATTA0003"),
        (104, 2, "ATTA0004"), (105, 2, "ATTA0005"), (106, 2, "ATTA0006"),
        (107, 3, "NOTE0001"),
    ])

    values = [
        ("title", TITLE_OK), ("title", TITLE_CN), ("title", TITLE_BROKEN_STORAGE),
        ("title", TITLE_RELATIVE), ("title", TITLE_BROKEN_ABSOLUTE),
        ("title", TITLE_DELETED), ("title", TITLE_DELETED_CHILD),
        ("title", TITLE_ABSOLUTE_OK), ("title", TITLE_BOOK),
        ("DOI", DOI_OK), ("DOI", DOI_BROKEN),
        ("date", "2020-05-01"), ("date", "2024"), ("date", "2019"), ("date", "2021"),
        ("date", "2018"), ("date", "2017"), ("date", "2022"), ("date", "2015"),
        ("extra", "CNKI: CNKI20240301"), ("extra", "CSTR: 32123.14.2024.0301"),
        ("publicationTitle", "中国农业科学"),
        ("bookTitle", "农业出版社"),
        ("abstractNote", "一篇没有本地 PDF 的摘要"),
        ("url", "https://example.invalid/paper"),
    ]
    conn.executemany("INSERT INTO itemDataValues VALUES (?, ?)",
                     [(index + 1, value) for index, (_field, value) in enumerate(values)])
    vid = {(name, value): index + 1 for index, (name, value) in enumerate(values)}
    conn.executemany("INSERT INTO itemData VALUES (?, ?, ?)", [
        (1, 1, vid[("title", TITLE_OK)]), (1, 2, vid[("DOI", DOI_OK)]),
        (1, 3, vid[("date", "2020-05-01")]),
        (2, 1, vid[("title", TITLE_CN)]), (2, 3, vid[("date", "2024")]),
        (2, 4, vid[("extra", "CNKI: CNKI20240301")]),
        (2, 5, vid[("publicationTitle", "中国农业科学")]),
        (2, 7, vid[("abstractNote", "一篇没有本地 PDF 的摘要")]),
        (2, 8, vid[("url", "https://example.invalid/paper")]),
        (3, 1, vid[("title", TITLE_BROKEN_STORAGE)]), (3, 2, vid[("DOI", DOI_BROKEN)]),
        (3, 3, vid[("date", "2019")]),
        (4, 1, vid[("title", TITLE_RELATIVE)]), (4, 3, vid[("date", "2021")]),
        (5, 1, vid[("title", TITLE_BROKEN_ABSOLUTE)]), (5, 3, vid[("date", "2018")]),
        (6, 1, vid[("title", TITLE_DELETED)]), (6, 3, vid[("date", "2017")]),
        (7, 1, vid[("title", TITLE_DELETED_CHILD)]), (7, 3, vid[("date", "2022")]),
        (8, 1, vid[("title", TITLE_ABSOLUTE_OK)]), (8, 3, vid[("date", "2015")]),
        (9, 1, vid[("title", TITLE_BOOK)]),
        (9, 4, vid[("extra", "CSTR: 32123.14.2024.0301")]),
        (9, 6, vid[("bookTitle", "农业出版社")]),
    ])

    conn.executemany("INSERT INTO creators VALUES (?, ?, ?, ?)", [
        (1, "Jane", "Smith", 0), (2, "", "张三", 1),
    ])
    conn.executemany("INSERT INTO itemCreators VALUES (?, ?, ?, ?)",
                     [(1, 1, 1, 0), (2, 2, 1, 0), (7, 2, 1, 0)])

    conn.executemany("INSERT INTO collections VALUES (?, ?, ?, ?)", [
        (1, "CRISPR", None, "COLL0001"),
        (2, "方法", 1, "COLL0002"),
        (3, "空分类", None, "COLL0003"),
    ])
    conn.executemany("INSERT INTO collectionItems VALUES (?, ?, ?)", [
        (1, 1, 0), (1, 2, 1), (1, 3, 2), (2, 4, 0), (2, 5, 1),
    ])

    # 已删条目：6 号整体删除；105 号附件单独删除 → 7 号变成「实际无 PDF」。
    conn.execute("INSERT INTO deletedItems VALUES (6)")
    conn.execute("INSERT INTO deletedItems VALUES (105)")

    conn.executemany("INSERT INTO itemAttachments VALUES (?, ?, ?, ?, ?)", [
        # parent,   linkMode, contentType, path
        (101, 1, 0, "application/pdf", "storage:ok.pdf"),
        (102, 3, 0, "application/pdf", "storage:gone.pdf"),
        (103, 4, 2, "application/pdf", "attachments:papers/rel.pdf"),
        (104, 5, 2, "application/pdf", str(lib.absolute_missing)),
        (105, 7, 0, "application/pdf", "storage:deleted.pdf"),
        (106, 8, 2, "application/pdf", str(lib.absolute_ok)),
    ])
    conn.execute("INSERT INTO itemNotes VALUES (107, NULL)")
    conn.commit()
    return lib, conn


def make_appdata(tmp: Path, data_dir: Path, *, base: str = "") -> Path:
    """``%APPDATA%`` 替身：profiles.ini + prefs.js，全部只读被读。"""
    appdata = tmp / "AppData" / "Roaming"
    zdir = appdata / "Zotero" / "Zotero"
    profile = zdir / "Profiles" / "p.default"
    profile.mkdir(parents=True, exist_ok=True)
    _write(zdir / "profiles.ini",
           "[Profile0]\nName=default\nIsRelative=1\nPath=Profiles/p.default\n"
           "Default=1\n")
    lines = ['user_pref("extensions.zotero.useDataDir", true);',
             'user_pref("extensions.zotero.dataDir", "%s");'
             % str(data_dir).replace("\\", "\\\\"),
             'user_pref("extensions.zotero.httpServer.localAPI.enabled", false);']
    if base:
        lines.append('user_pref("extensions.zotero.baseAttachmentPath", "%s");'
                     % base.replace("\\", "\\\\"))
    _write(profile / "prefs.js", "\n".join(lines) + "\n")
    return appdata


def status_for(lib: Library) -> ZoteroStatus:
    return ZoteroStatus(
        installed=True, exe_path=str(lib.data_dir / "zotero.exe"), source="registry",
        data_dir=str(lib.data_dir), sqlite_path=str(lib.db_path), sqlite_exists=True,
        base_attachment_path=str(lib.base), version="7.0.15")


def no_registry(_hive, _path, subkeys=False):
    return [] if subkeys else {}


def dead_http(url, timeout):
    raise OSError("nothing is listening on loopback")


# --------------------------------------------------------------------------- #
# 1. 只读扫描：五种状态各归各位
# --------------------------------------------------------------------------- #
class MissingScan(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.lib, self.conn = make_library(self.tmp / "Zotero")
        self.addCleanup(self.conn.close)
        self.temp_root = self.tmp / "portable" / "temp"
        self.temp_root.mkdir(parents=True)
        self.status = status_for(self.lib)

    def _scan(self, **kwargs):
        return scan_missing_pdfs(self.status, self.temp_root, **kwargs)

    def test_the_five_kinds_of_missing_are_told_apart(self):
        payload = self._scan()
        keys = {item["item_key"] for item in payload["items"]}
        self.assertEqual(keys, {"ITEM0002", "ITEM0003", "ITEM0005", "ITEM0007",
                                "ITEM0009"})
        reasons = {item["item_key"]: item["missing_reason"] for item in payload["items"]}
        self.assertEqual(reasons["ITEM0002"], MISSING_NO_PDF)
        self.assertEqual(reasons["ITEM0007"], MISSING_NO_PDF)
        self.assertEqual(reasons["ITEM0009"], MISSING_NO_PDF)
        self.assertEqual(reasons["ITEM0003"], MISSING_BROKEN_LINK)
        self.assertEqual(reasons["ITEM0005"], MISSING_BROKEN_LINK)
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["no_pdf_count"], 3)
        self.assertEqual(payload["broken_link_count"], 2)
        self.assertEqual(payload["scanned"], 8, "已删条目 6 号不该被扫描到")
        self.assertEqual(payload["source"], "sqlite")
        self.assertTrue(payload["read_only"])

    def test_items_that_really_have_a_local_pdf_are_skipped(self):
        payload = self._scan()
        keys = {item["item_key"] for item in payload["items"]}
        for key in ("ITEM0001", "ITEM0004", "ITEM0008", "ITEM0006"):
            self.assertNotIn(key, keys, "%s 有可用的本地 PDF（或已删除），不该上报" % key)

    def test_broken_paths_name_the_exact_file_we_looked_for(self):
        payload = self._scan()
        by_key = {item["item_key"]: item for item in payload["items"]}
        self.assertEqual(by_key["ITEM0003"]["broken_paths"],
                         [str(self.lib.expected_storage_gone)])
        self.assertEqual(by_key["ITEM0005"]["broken_paths"],
                         [str(self.lib.absolute_missing)])
        self.assertEqual(by_key["ITEM0002"]["broken_paths"], [],
                         "无附件不是断链：没有路径可指")

    def test_metadata_is_rich_enough_to_rebuild_a_candidate(self):
        payload = self._scan()
        chinese = next(item for item in payload["items"] if item["item_key"] == "ITEM0002")
        self.assertEqual(chinese["title"], TITLE_CN)
        self.assertEqual(chinese["authors"], ["张三"])
        self.assertEqual(chinese["year"], 2024)
        self.assertEqual(chinese["venue"], "中国农业科学")
        self.assertIn("CNKI20240301", chinese["extra"])
        self.assertEqual(chinese["collections"], ["CRISPR"])
        self.assertEqual(chinese["select_uri"],
                         "zotero://select/library/items/ITEM0002")
        self.assertTrue(chinese["url"].startswith("https://"))

        book = next(item for item in payload["items"] if item["item_key"] == "ITEM0009")
        self.assertEqual(book["venue"], "农业出版社", "bookTitle 也要算 venue")

        broken = next(item for item in payload["items"] if item["item_key"] == "ITEM0003")
        self.assertEqual(broken["doi"], DOI_BROKEN)
        self.assertEqual(broken["authors"], [], "没有作者的条目不该凭空造一个")

    def test_collections_come_back_for_the_dropdown(self):
        payload = self._scan()
        names = [entry["name"] for entry in payload["collections"]]
        self.assertEqual(names, sorted(["CRISPR", "方法", "空分类"],
                                       key=lambda value: (value.casefold(), value)))
        by_key = {entry["key"]: entry for entry in payload["collections"]}
        self.assertEqual(by_key["COLL0002"]["parent_key"], "COLL0001")
        self.assertEqual(by_key["COLL0001"]["item_count"], 3)
        self.assertEqual(by_key["COLL0003"]["item_count"], 0)

        direct = read_zotero_collections(self.status, self.temp_root)
        self.assertEqual([entry["key"] for entry in direct],
                         [entry["key"] for entry in payload["collections"]])

    def test_collection_filter_narrows_without_widening(self):
        payload = self._scan(collection_key="COLL0002")
        self.assertEqual({item["item_key"] for item in payload["items"]}, {"ITEM0005"})
        self.assertEqual(payload["collection_key"], "COLL0002")
        self.assertEqual(payload["total"], 1)

        empty = self._scan(collection_key="COLL0003")
        self.assertEqual(empty["items"], [])
        self.assertEqual(empty["scanned"], 0, "空分类里没有任何条目可扫")

    def test_nothing_is_changed_and_no_snapshot_is_left_behind(self):
        prefs = self.tmp / "AppData" / "Roaming" / "Zotero" / "Zotero" / "Profiles" / \
            "p.default" / "prefs.js"
        make_appdata(self.tmp, self.lib.data_dir, base=str(self.lib.base))
        before = {"db": (_sha(self.lib.db_path), self.lib.db_path.stat().st_mtime_ns),
                  "prefs": (_sha(prefs), prefs.stat().st_mtime_ns)}
        self.assertTrue(Path(str(self.lib.db_path) + "-wal").is_file(),
                        "夹具必须先造出未 checkpoint 的 WAL")

        self._scan()
        self._scan(collection_key="COLL0001")
        read_zotero_collections(self.status, self.temp_root)

        self.assertEqual((_sha(self.lib.db_path),
                          self.lib.db_path.stat().st_mtime_ns), before["db"])
        self.assertEqual((_sha(prefs), prefs.stat().st_mtime_ns), before["prefs"])
        self.assertEqual(list(self.temp_root.iterdir()), [],
                         "三次读取之后临时快照必须零残留")

    def test_a_missing_database_is_a_normal_refusal(self):
        broken = ZoteroStatus(data_dir=str(self.tmp / "nowhere"))
        with self.assertRaises(ZoteroError) as caught:
            scan_missing_pdfs(broken, self.temp_root)
        self.assertEqual(caught.exception.code, "E_ZOTERO_NO_INDEX")
        self.assertEqual(list(self.temp_root.iterdir()), [])

    def test_the_service_wraps_the_same_read(self):
        service = ZoteroService(self.tmp / "portable", PortableConfig(),
                                reg_reader=no_registry,
                                appdata_dir=make_appdata(self.tmp, self.lib.data_dir,
                                                         base=str(self.lib.base)),
                                http_get=dead_http)
        payload = service.scan_missing_pdfs()
        self.assertEqual(payload["total"], 5)
        self.assertEqual(len(service.list_collections()), 3)
        self.assertEqual(list((self.tmp / "portable" / "temp").iterdir()), [])


# --------------------------------------------------------------------------- #
# 2. 回流协议：lm.candidates.v1 严格通过 Wave 16 的校验
# --------------------------------------------------------------------------- #
class CandidatesBridge(unittest.TestCase):
    def _items(self):
        return [
            {"item_key": "ITEM0002", "item_type": "journalArticle", "title": TITLE_CN,
             "authors": ["张三", "李四"], "year": 2024, "doi": None,
             "venue": "中国农业科学", "abstract": "摘要", "url": "https://example.invalid/a",
             "extra": "CNKI: CNKI20240301",
             "collections": ["CRISPR"], "missing_reason": MISSING_NO_PDF,
             "broken_paths": [], "select_uri": "zotero://select/library/items/ITEM0002"},
            {"item_key": "ITEM0009", "item_type": "book", "title": TITLE_BOOK,
             "authors": ["王五"], "year": 2015, "doi": None, "venue": "农业出版社",
             "abstract": "", "url": "", "extra": "CSTR: 32123.14.2024.0301",
             "collections": [], "missing_reason": MISSING_NO_PDF,
             "broken_paths": [], "select_uri": "zotero://select/library/items/ITEM0009"},
            {"item_key": "ITEM0003", "item_type": "journalArticle",
             "title": TITLE_BROKEN_STORAGE, "authors": ["Jane Smith"], "year": 2019,
             "doi": DOI_BROKEN, "venue": "", "abstract": "", "url": "",
             "extra": "", "collections": ["CRISPR"],
             "missing_reason": MISSING_BROKEN_LINK,
             "broken_paths": ["/nowhere/gone.pdf"],
             "select_uri": "zotero://select/library/items/ITEM0003"},
            {"item_key": "ITEM0000", "item_type": "journalArticle", "title": "",
             "authors": [], "year": None, "doi": None, "venue": "", "abstract": "",
             "url": "", "extra": "", "collections": [],
             "missing_reason": MISSING_NO_PDF, "broken_paths": [], "select_uri": ""},
        ]

    def test_the_payload_passes_wave16_validation_untouched(self):
        payload = missing_items_to_candidates_payload(self._items(),
                                                       collection_name="CRISPR")
        self.assertEqual(payload["schema"], "lm.candidates.v1")
        self.assertEqual(payload["source"], MISSING_PDF_SOURCE)
        self.assertEqual(payload["query"], "CRISPR")
        parsed = parse_candidates_payload(payload)
        self.assertEqual(parsed["total"], 3, "没有身份的 ITEM0000 必须被丢掉")
        self.assertEqual(parsed["skipped"], [], "其余三条一条都不许被拒")
        self.assertEqual(parsed["zh_count"], 2)
        self.assertEqual(parsed["en_count"], 1)

    def test_chinese_without_a_doi_keeps_its_cnki_identity(self):
        parsed = parse_candidates_payload(
            missing_items_to_candidates_payload(self._items()))
        chinese = next(item for item in parsed["items"]
                       if item["title"] == TITLE_CN)
        self.assertIsNone(chinese["doi"])
        self.assertEqual(chinese["external_ids"], {"cnki_id": "CNKI20240301"})
        self.assertEqual(chinese["work_key"], "cnki:CNKI20240301")
        self.assertEqual(chinese["first_author_family"], "张三")
        self.assertEqual(chinese["journal"], "中国农业科学")

    def test_cstr_is_mined_out_of_the_extra_field(self):
        parsed = parse_candidates_payload(
            missing_items_to_candidates_payload(self._items()))
        book = next(item for item in parsed["items"] if item["title"] == TITLE_BOOK)
        self.assertEqual(book["external_ids"], {"cstr": "32123.14.2024.0301"})
        self.assertEqual(book["kind"], "BOOK", "itemType=book 必须映射成 BOOK")

    def test_notes_carry_provenance_and_the_broken_path(self):
        parsed = parse_candidates_payload(
            missing_items_to_candidates_payload(self._items()))
        broken = next(item for item in parsed["items"]
                      if item["title"] == TITLE_BROKEN_STORAGE)
        self.assertIn("zotero_item_key=ITEM0003", broken["notes"])
        self.assertIn("missing_reason=broken_link", broken["notes"])
        self.assertIn("broken_paths=/nowhere/gone.pdf", broken["notes"])

    def test_a_javascript_url_never_becomes_a_candidate_link(self):
        items = [{"item_key": "X", "title": "T", "authors": [], "year": 2020,
                  "doi": None, "venue": "", "abstract": "", "url": "javascript:alert(1)",
                  "extra": "", "collections": [], "missing_reason": MISSING_NO_PDF,
                  "broken_paths": [], "select_uri": ""}]
        parsed = parse_candidates_payload(missing_items_to_candidates_payload(items))
        self.assertIsNone(parsed["items"][0]["landing_url"])


# --------------------------------------------------------------------------- #
# 3. HTTP：collections / missing-pdfs / import-missing 端到端
# --------------------------------------------------------------------------- #
class HttpSandbox(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "portable"
        init_portable_root(self.root)
        self.web = self.tmp / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text(
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '</head><body><div id="root"></div></body></html>', encoding="utf-8")

        self.library = self.tmp / "library"
        self.library.mkdir()
        database = Database(self.root)
        database.register_library("lib-a", "A", str(self.library))
        database.close()

        self.lib, self.conn = make_library(self.tmp / "Zotero")
        self.addCleanup(self.conn.close)
        self.appdata = make_appdata(self.tmp, self.lib.data_dir, base=str(self.lib.base))

    def _service(self) -> ZoteroService:
        return ZoteroService(self.root, PortableConfig(), reg_reader=no_registry,
                             appdata_dir=self.appdata, http_get=dead_http)

    async def _serve(self, service=None):
        app = create_app(self.root, self.web, zotero_service=service or self._service())
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        from litman.server import app as app_module  # noqa: PLC0415

        guard = app[getattr(app_module, "GUARD")]
        guard.bind(client.server.port)
        self.headers = {"X-Litman-Token": guard.token}
        return app, client

    def _rows(self, sql: str, params=()) -> list:
        database = Database(self.root)
        try:
            return database._conn.execute(sql, params).fetchall()
        finally:
            # 立刻释放：同一个进程里同时持有两把 .litman.lock 会被拒（E_DB_LOCKED），
            # 而 HTTP 处理器自己还要开一次短连接。
            database.close()


class ZoteroMissingHttp(HttpSandbox):
    async def test_collections_lists_keys_names_and_counts(self):
        _app, client = await self._serve()
        response = await client.get("/api/zotero/collections", headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["anchor"], "zotero-setup")
        self.assertTrue(payload["read_only"])
        by_key = {entry["key"]: entry for entry in payload["collections"]}
        self.assertEqual(by_key["COLL0001"]["name"], "CRISPR")
        self.assertEqual(by_key["COLL0002"]["parent_key"], "COLL0001")
        self.assertEqual(by_key["COLL0001"]["item_count"], 3)
        self.assertEqual(list((self.root / "temp").iterdir()), [],
                         "列分类之后临时快照必须清空")

    async def test_missing_pdfs_reports_counts_items_and_alignment(self):
        _app, client = await self._serve()
        response = await client.get("/api/zotero/missing-pdfs", headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["no_pdf_count"], 3)
        self.assertEqual(payload["broken_link_count"], 2)
        self.assertEqual(len(payload["items"]), 5)
        self.assertEqual(len(payload["collections"]), 3)
        self.assertIn("alignment", payload)
        self.assertEqual(payload["alignment"]["read_only"], True)
        self.assertEqual(payload["anchor"], "zotero-setup")
        keys = {item["item_key"] for item in payload["items"]}
        self.assertNotIn("ITEM0001", keys)

    async def test_the_collection_query_parameter_filters_the_scan(self):
        _app, client = await self._serve()
        response = await client.get("/api/zotero/missing-pdfs?collection=COLL0002"
                                    "&limit=10", headers=self.headers)
        payload = await response.json()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["item_key"], "ITEM0005")
        self.assertEqual(payload["collection_key"], "COLL0002")

        filtered = await client.get("/api/zotero/missing-pdfs?collection=COLL0003",
                                    headers=self.headers)
        self.assertEqual((await filtered.json())["total"], 0)

    async def test_import_missing_writes_metadata_and_a_queued_job_only(self):
        _app, client = await self._serve()
        response = await client.post(
            "/api/zotero/import-missing",
            json={"library_id": "lib-a",
                  "item_keys": ["ITEM0002", "ITEM0009", "ITEM0003"]},
            headers=self.headers)
        self.assertEqual(response.status, 200, await response.text())
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["imported"], 3)
        self.assertEqual(payload["skipped_existing"], 0)
        self.assertEqual(payload["rejected"], 0)
        self.assertEqual(payload["selected"], 3)
        self.assertEqual(payload["source"], MISSING_PDF_SOURCE)
        self.assertIsNotNone(payload["job_id"])

        rows = self._rows("SELECT id, kind, stage FROM jobs")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "CANDIDATE_IMPORT")
        self.assertEqual(rows[0]["stage"], "QUEUED", "ADR-0002/0003：绝不写 SUCCESS")
        self.assertEqual([row["stage"] for row in
                          self._rows("SELECT stage FROM jobs")], ["QUEUED"])

        works = self._rows("SELECT id, doi, title, external_ids_json FROM works")
        self.assertEqual(len(works), 3)
        dois = {row["doi"] for row in works if row["doi"]}
        self.assertEqual(dois, {DOI_BROKEN})
        chinese = next(row for row in works
                       if row["title"] == TITLE_CN)
        self.assertIn("CNKI20240301", chinese["external_ids_json"])
        # 导入只写元数据：文献库里一个 PDF 都不该多出来。
        self.assertEqual(list(self.library.iterdir()), [])

    async def test_import_missing_is_idempotent(self):
        _app, client = await self._serve()
        body = {"library_id": "lib-a", "item_keys": ["ITEM0002", "ITEM0003"]}
        first = await (await client.post("/api/zotero/import-missing", json=body,
                                        headers=self.headers)).json()
        self.assertEqual(first["imported"], 2)
        self.assertEqual(first["skipped_existing"], 0)
        works_after_first = len(self._rows("SELECT id FROM works"))

        second = await (await client.post("/api/zotero/import-missing", json=body,
                                         headers=self.headers)).json()
        self.assertEqual(second["imported"], 2)
        self.assertEqual(second["skipped_existing"], 2,
                         "第二次必须认出「这几篇我已经有了」")
        self.assertEqual(len(self._rows("SELECT id FROM works")), works_after_first,
                         "幂等：works 行数不许增长")
        self.assertEqual(len(self._rows("SELECT id FROM jobs")), 2)

    async def test_import_missing_without_item_keys_takes_the_whole_scan(self):
        _app, client = await self._serve()
        payload = await (await client.post("/api/zotero/import-missing",
                                           json={"library_id": "lib-a"},
                                           headers=self.headers)).json()
        self.assertEqual(payload["imported"], 5)
        self.assertEqual(payload["missing_total"], 5)
        self.assertEqual(len(self._rows("SELECT id FROM works")), 5)

    async def test_import_missing_validates_library_and_selection(self):
        _app, client = await self._serve()
        missing_library = await client.post("/api/zotero/import-missing",
                                            json={"item_keys": ["ITEM0002"]},
                                            headers=self.headers)
        self.assertEqual(missing_library.status, 400)
        self.assertEqual((await missing_library.json())["error"], "E_LIBRARY_MISSING")

        ghost = await client.post("/api/zotero/import-missing",
                                  json={"library_id": "lib-a",
                                        "item_keys": ["NOT-THERE"]},
                                  headers=self.headers)
        self.assertEqual(ghost.status, 400)
        self.assertEqual((await ghost.json())["error"], "E_ZOTERO_NO_SELECTION")
        self.assertEqual(len(self._rows("SELECT id FROM works")), 0)

        unknown_library = await client.post("/api/zotero/import-missing",
                                            json={"library_id": "lib-ghost",
                                                  "item_keys": ["ITEM0002"]},
                                            headers=self.headers)
        self.assertEqual(unknown_library.status, 400)
        self.assertEqual((await unknown_library.json())["error"], "E_LIBRARY_MISSING")

    async def test_a_too_large_selection_is_refused_before_any_work(self):
        _app, client = await self._serve()
        keys = ["K%05d" % index for index in range(MAX_MISSING_ITEMS + 1)]
        response = await client.post("/api/zotero/import-missing",
                                     json={"library_id": "lib-a", "item_keys": keys},
                                     headers=self.headers)
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "E_ZOTERO_IMPORT_LIMIT")


# --------------------------------------------------------------------------- #
# 4. CLI
# --------------------------------------------------------------------------- #
class ZoteroMissingCli(unittest.TestCase):
    """命令行只读清单：``zotero-missing`` 与 HTTP 面板必须是同一件事。

    CLI 没有 ``--appdata`` 这种测试专用开关，所以这里把探测的四层依赖全部换掉：
    ``%APPDATA%``、注册表、常见安装目录、回环探活。换掉之后这条命令连真实的
    Zotero 一次都不碰，也不会去看开发机自己的数据目录。
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "portable"
        init_portable_root(self.root)
        self.lib, self.conn = make_library(self.tmp / "Zotero")
        self.addCleanup(self.conn.close)
        self.appdata = make_appdata(self.tmp, self.lib.data_dir, base=str(self.lib.base))

    def invoke(self, argv):
        stream = io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(
                zotero_module, "_default_appdata_dir", return_value=self.appdata))
            stack.enter_context(mock.patch.object(
                zotero_module, "_default_http_get", side_effect=OSError("refused")))
            stack.enter_context(mock.patch.object(
                zotero_module, "_default_reg_reader", no_registry))
            stack.enter_context(mock.patch.object(
                zotero_module, "_default_common_exe_paths", return_value=[]))
            with contextlib.redirect_stdout(stream):
                code = cli.main(list(argv))
        return code, stream.getvalue()

    def test_zotero_missing_lists_counts_and_items(self):
        code, text = self.invoke(["zotero-missing", "--portable-root", str(self.root),
                                  "--json"])
        self.assertEqual(code, cli.EXIT_OK)
        payload = json.loads(text)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], 5)
        self.assertEqual(payload["no_pdf_count"], 3)
        self.assertEqual(payload["broken_link_count"], 2)
        self.assertEqual(len(payload["items"]), 5)

    def test_zotero_missing_can_be_scoped_to_one_collection(self):
        code, text = self.invoke(["zotero-missing", "--portable-root", str(self.root),
                                  "--collection", "COLL0002", "--json"])
        self.assertEqual(code, cli.EXIT_OK)
        payload = json.loads(text)
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["items"][0]["item_key"], "ITEM0005")

    def test_zotero_missing_prints_a_readable_table_without_json(self):
        code, text = self.invoke(["zotero-missing", "--portable-root", str(self.root)])
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("缺 PDF: 5", text)
        self.assertIn("ITEM0003", text)
        self.assertIn("断链", text)
        self.assertIn("无PDF", text)


# --------------------------------------------------------------------------- #
# 5. 防泄露 + 前端契约
# --------------------------------------------------------------------------- #
class NoPersonalPaths(unittest.TestCase):
    """本波新增/修改的仓库文件里不得出现开发机真实路径。"""

    FILES = (
        SRC / "litman" / "integrations" / "zotero.py",
        SRC / "litman" / "server" / "zotero_api.py",
        SRC / "litman" / "cli.py",
        Path(__file__).resolve(),
        UI / "types.ts",
        UI / "api.ts",
        UI / "i18n" / "en.ts",
        UI / "pages" / "DiscoverPage.tsx",
        UI / "pages" / "HelpPage.tsx",
    )

    def test_no_leaks(self):
        for path in self.FILES:
            self.assertTrue(path.is_file(), path)
            text = read_page_source(path)
            for fragment in LEAK_PATTERNS:
                with self.subTest(path=path.name, fragment=fragment):
                    self.assertNotIn(fragment, text)


class FrontendContract(unittest.TestCase):
    """面板与指南必须真的接上了后端，而不是只在测试里存在。"""

    def _read(self, name: str) -> str:
        return read_page_source(UI / "pages" / name)

    def test_the_discover_page_carries_the_reverse_scan_panel(self):
        text = self._read("DiscoverPage.tsx")
        for needle in ("zoteroMissingPdfs", "zoteroImportMissing", "zoteroCollections",
                       "missing-pdfs", "import-missing", "无 PDF", "链接失效",
                       "在 Zotero 中打开", "导入已选条目"):
            self.assertIn(needle, text, "DiscoverPage 缺少 %s" % needle)

    def test_the_help_page_documents_the_whole_zotero_story(self):
        text = self._read("HelpPage.tsx")
        self.assertIn('id="zotero-setup"', text)
        for needle in ("链接到原始位置", "baseAttachmentPath", "zotero-missing",
                       "反向", "只读", "prefs.js"):
            self.assertIn(needle, text, "HelpPage 的 Zotero 章节缺少 %s" % needle)

    def test_the_api_types_and_dictionary_agree(self):
        types = read_types(UI / "types.ts")
        api = (UI / "api.ts").read_text(encoding="utf-8")
        dictionary = (UI / "i18n" / "en.ts").read_text(encoding="utf-8")
        for name in ("ZoteroCollection", "ZoteroMissingItem", "ZoteroMissingPayload",
                     "ZoteroImportMissingPayload"):
            self.assertIn("interface %s" % name, types)
        for call in ("zoteroCollections", "zoteroMissingPdfs", "zoteroImportMissing"):
            self.assertIn(call, api)
        self.assertIn("从 Zotero 扫描缺 PDF 条目", dictionary)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
