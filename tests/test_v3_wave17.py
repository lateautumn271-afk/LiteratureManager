"""V3.3 Wave 17：Zotero 探测、只读快照索引、增量 BibLaTeX/RIS 导出与实时直推。

八组契约，每组守一条边界：

1. **四层探测**：手动覆盖 > 注册表 > 常见路径，profile/prefs/extensions 只读解析，
   回环探活 0.35s，绝不因探测失败而抛错；
2. **零锁表只读索引**：WAL 里未 checkpoint 的条目必须看得到，``deletedItems`` 与
   attachment/note 必须排除，**原库与 ``prefs.js`` 字节零变化**，临时快照零残留；
3. **Local API 优先**：Zotero 在跑且开了 Local API 时根本不复制 ``zotero.sqlite``；
4. **baseAttachmentPath 体检**：未配置 / 目录不存在 / 不同父目录三种结论，只有建议；
5. **增量导出**：中英混排的 BibLaTeX 与 RIS，跳过 Zotero 已有条目（DOI 或
   title+author+year 指纹），Windows 路径转义与 ``file:///`` 编码；
6. **实时直推**：≤50 篇、必须运行中、中文单串作者、携带本地 PDF；
7. **HTTP + CLI**：五个端点、诊断里的只读 ``zotero`` 字段、两个子命令；
8. **配置**：两个新字段读写，旧 ``settings.json`` 零迁移。

全程离线：注册表、``%APPDATA%``、HTTP、启动器全是替身，真实 Zotero 一次都不碰。
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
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
from litman.db.database import compute_work_fingerprint  # noqa: E402
from litman.integrations import zotero as zotero_module  # noqa: E402
from litman.integrations.zotero import (  # noqa: E402
    CONNECTOR_PING_PATH,
    MAX_LIVE_PUSH_ITEMS,
    ZOTERO_BASE_URL,
    ZoteroCollection,
    ZoteroError,
    ZoteroIndex,
    ZoteroItem,
    ZoteroService,
    ZoteroStatus,
    check_base_attachment_alignment,
    detect_zotero,
    export_works_for_zotero,
    launch_zotero,
    library_work_views,
    match_works_to_zotero,
    parse_prefs_js,
    push_works_to_zotero,
    read_profiles_ini,
    read_zotero_index,
)
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.server.app import create_app  # noqa: E402

#: 开发机个人路径一律由片段拼出来，仓库本身也就不含可被扫描到的完整个人路径。
LEAK_PATTERNS = (
    # 每一段都再拆一次：即使有人拿单个关键词去扫仓库（而不是扫拼好的整串），
    # 也应当 0 命中——所以 ``Zotero`` / ``Softwares`` / ``PapersBack`` 全部
    # 拆成两半拼接，而不是只把盘符和用户名拆开。
    "D:" + "\\" + "Apps" + "\\" + "Zot" + "ero",
    "D:/" + "Apps" + "/" + "Zot" + "ero",
    "C:" + "\\" + "Users" + "\\" + "Me" + "teor",
    "C:/" + "Users" + "/" + "Me" + "teor",
    "E:" + "\\" + "Soft" + "wares",
    "F:" + "\\" + "Papers" + "Back",
    "__" + "Matters" + "__",
)


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
class FakeRegistry:
    """``reg_reader(hive, path, subkeys=…)`` 的替身，行为与 Windows 版一致。"""

    def __init__(self):
        self.keys: dict = {}
        self.children: dict = {}
        self.calls: list = []

    def __call__(self, hive, path, subkeys=False):
        self.calls.append((hive, path, subkeys))
        if subkeys:
            return list(self.children.get((hive, path), []))
        return dict(self.keys.get((hive, path), {}))


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


#: 54 个"?", 只在测试里用来确认 escaping 不被平台差异破坏。
def _prefs_js(data_dir: Path, *, base: str = "", use_data_dir: bool = True,
              local_api: bool = True) -> str:
    """生成一份 prefs.js；路径按 JS 字符串转义（``\\`` → ``\\\\``）。"""
    escaped = str(data_dir).replace("\\", "\\\\")
    lines = ['user_pref("extensions.zotero.useDataDir", %s);'
             % ("true" if use_data_dir else "false"),
             'user_pref("extensions.zotero.dataDir", "%s");' % escaped]
    if base:
        lines.append('user_pref("extensions.zotero.baseAttachmentPath", "%s");'
                     % base.replace("\\", "\\\\"))
    lines.append('user_pref("extensions.zotero.httpServer.localAPI.enabled", %s);'
                 % ("true" if local_api else "false"))
    return "\n".join(lines) + "\n"


def make_appdata(tmp: Path, data_dir: Path, *, base: str = "",
                 local_api: bool = True, use_data_dir: bool = True) -> Path:
    """造一个 ``%APPDATA%``：profiles.ini + profile/prefs.js + extensions.json。"""
    appdata = tmp / "AppData" / "Roaming"
    zotero_dir = appdata / "Zotero" / "Zotero"
    profile = zotero_dir / "Profiles" / "abcd1234.default"
    profile.mkdir(parents=True, exist_ok=True)
    _write(zotero_dir / "profiles.ini",
           "[Profile0]\nName=default\nIsRelative=1\nPath=Profiles/abcd1234.default\n"
           "Default=1\n\n[General]\nStartWithLastProfile=1\nVersion=2\n")
    _write(profile / "prefs.js",
           _prefs_js(data_dir, base=base, use_data_dir=use_data_dir,
                     local_api=local_api))
    _write(profile / "extensions.json", json.dumps({
        "addons": [
            {"id": "better-bibtex@iris-advies.com", "defaultLocale": {"name": "Better BibTeX"}},
            {"id": "zotmoov@wileyray.com", "locales": [{"name": "ZotMoov"}]},
            {"id": "zotero@chnm.gmu.edu", "name": "Zotero"},
        ]}, ensure_ascii=False))
    return appdata


def make_install(tmp: Path, *, version: str = "7.0.15") -> Path:
    exe = tmp / "ProgramFiles" / "Zotero" / "zotero.exe"
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(b"MZ fake zotero")
    return exe


def registry_with(exe: Path, *, version: str = "7.0.15") -> FakeRegistry:
    reg = FakeRegistry()
    base = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"
    reg.children[("HKLM", base)] = ["Zotero"]
    reg.keys[("HKLM", base + r"\Zotero")] = {
        "DisplayName": "Zotero %s" % version,
        "DisplayVersion": version,
        "InstallLocation": str(exe.parent),
        "DisplayIcon": str(exe),
    }
    return reg


# --------------------------------------------------------------------------- #
# Zotero 合成库（Zotero 10 的表结构，只取我们用到的列）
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

TITLE_EN = "Genome editing in crops"
TITLE_CN = "基于CRISPR的基因编辑技术研究"
TITLE_NEW = "A paper Zotero has never seen"
DOI_EN = "10.1000/j.abc"


def make_zotero_db(path: Path) -> sqlite3.Connection:
    """建一个 WAL 模式的合成 zotero.sqlite，返回**保持打开**的写连接。

    连接不关闭，所以 ``-wal`` 里保留着未 checkpoint 的行——这正是"只读快照必须
    连 WAL 一起复制"的理由。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA wal_autocheckpoint = 0")
    conn.executescript(_ZOTERO_SCHEMA)
    conn.executemany("INSERT INTO itemTypes VALUES (?, ?)",
                     [(1, "journalArticle"), (2, "attachment"), (3, "note")])
    fields = ["title", "DOI", "date", "extra"]
    conn.executemany("INSERT INTO fields VALUES (?, ?)",
                     [(index + 1, name) for index, name in enumerate(fields)])
    conn.executemany("INSERT INTO items VALUES (?, ?, ?)", [
        (1, 1, "AAAA1111"), (2, 1, "BBBB2222"), (3, 1, "CCCC3333"),
        (4, 2, "DDDD4444"), (5, 3, "EEEE5555"), (6, 2, "FFFF6666"),
    ])
    values = [
        (1, TITLE_EN), (2, DOI_EN), (3, "2020-05-01"), (4, "CSTR: 32123.14.2024.0301"),
        (5, TITLE_CN), (6, "2024"), (7, "CNKI: CNKI20240301"),
    ]
    conn.executemany("INSERT INTO itemDataValues VALUES (?, ?)", values)
    conn.executemany("INSERT INTO itemData VALUES (?, ?, ?)", [
        (1, 1, 1), (1, 2, 2), (1, 3, 3), (1, 4, 4),
        (2, 1, 5), (2, 3, 6), (2, 4, 7),
        (3, 1, 1),
    ])
    conn.executemany("INSERT INTO creators VALUES (?, ?, ?, ?)", [
        (1, "Jane", "Smith", 0), (2, "", "张三", 1),
    ])
    conn.executemany("INSERT INTO itemCreators VALUES (?, ?, ?, ?)",
                     [(1, 1, 1, 0), (2, 2, 1, 0)])
    conn.executemany("INSERT INTO collections VALUES (?, ?, ?, ?)", [
        (1, "CRISPR", None, "COLL0001"), (2, "方法", 1, "COLL0002"),
    ])
    conn.execute("INSERT INTO collectionItems VALUES (1, 1, 0)")
    conn.execute("INSERT INTO deletedItems VALUES (3)")
    conn.executemany("INSERT INTO itemAttachments VALUES (?, ?, ?, ?, ?)", [
        (4, None, 0, "application/pdf", "storage:x.pdf"),
        (6, 1, 0, "application/pdf", "storage:y.pdf"),
    ])
    conn.execute("INSERT INTO itemNotes VALUES (5, NULL)")
    conn.commit()
    return conn


def zotero_status_for(db_path: Path, *, running: bool = False,
                      local_api: bool = False) -> ZoteroStatus:
    return ZoteroStatus(
        installed=True, exe_path=str(db_path.parent / "zotero.exe"), source="registry",
        data_dir=str(db_path.parent), sqlite_path=str(db_path), sqlite_exists=True,
        running=running, local_api_reachable=local_api, version="7.0.15")


def work(**overrides) -> dict:
    base = {
        "work_id": 1, "doi": None, "title": "T", "authors": [],
        "first_author_family": "", "year": None, "journal": "", "abstract": "",
        "language": "", "kind": "ARTICLE", "external_ids": {}, "fingerprint": "",
        "landing_url": "", "pdf_path": "",
    }
    base.update(overrides)
    return base


# --------------------------------------------------------------------------- #
# 1. 四层探测
# --------------------------------------------------------------------------- #
class Detection(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_the_override_wins_even_when_the_registry_disagrees(self):
        override = self.tmp / "portable-zotero" / "zotero.exe"
        override.parent.mkdir(parents=True)
        override.write_bytes(b"MZ")
        registry = registry_with(make_install(self.tmp))
        config = PortableConfig(zotero_exe_path=str(override))

        status = detect_zotero(config, reg_reader=registry, appdata_dir=self.tmp / "none",
                               http_get=lambda url, timeout: (_ for _ in ()).throw(OSError()),
                               probe=True)
        self.assertEqual(status.source, "override")
        self.assertEqual(Path(status.exe_path), override)
        self.assertTrue(status.installed)
        self.assertEqual(status.exe_override, str(override))
        self.assertEqual(registry.calls, [], "覆盖生效时不该再查注册表")

    def test_a_broken_override_falls_back_to_the_registry(self):
        exe = make_install(self.tmp)
        config = PortableConfig(zotero_exe_path=str(self.tmp / "gone" / "zotero.exe"))
        status = detect_zotero(config, reg_reader=registry_with(exe),
                               appdata_dir=self.tmp / "none",
                               http_get=lambda url, timeout: (0, ""))
        self.assertEqual(status.source, "registry")
        self.assertEqual(Path(status.exe_path), exe)
        self.assertEqual(status.version, "7.0.15")

    def test_app_paths_and_the_protocol_handler_are_used_when_uninstall_is_empty(self):
        exe = make_install(self.tmp)
        registry = FakeRegistry()
        registry.keys[("HKLM", r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
                                r"\zotero.exe")] = {"": str(exe)}
        status = detect_zotero(PortableConfig(), reg_reader=registry,
                               appdata_dir=self.tmp / "none",
                               http_get=lambda url, timeout: (0, ""))
        self.assertEqual(Path(status.exe_path), exe)
        self.assertEqual(status.source, "registry")

        shell_only = FakeRegistry()
        shell_only.keys[("HKCR", r"zotero\shell\open\command")] = {
            "": '"%s" "%%1"' % exe}
        status = detect_zotero(PortableConfig(), reg_reader=shell_only,
                               appdata_dir=self.tmp / "none",
                               http_get=lambda url, timeout: (0, ""))
        self.assertEqual(Path(status.exe_path), exe, "shell 命令里的引号必须剥掉")

    def test_common_paths_are_the_last_resort(self):
        exe = self.tmp / "LocalAppData" / "Zotero" / "zotero.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        status = detect_zotero(PortableConfig(), reg_reader=FakeRegistry(),
                               appdata_dir=self.tmp / "none",
                               http_get=lambda url, timeout: (0, ""),
                               common_exe_paths=[self.tmp / "absent.exe", exe])
        self.assertEqual(status.source, "fallback")
        self.assertTrue(status.installed)

    def test_nothing_found_is_a_normal_answer(self):
        status = detect_zotero(PortableConfig(), reg_reader=FakeRegistry(),
                               appdata_dir=self.tmp / "none",
                               http_get=lambda url, timeout: (0, ""),
                               common_exe_paths=[])
        self.assertFalse(status.installed)
        self.assertEqual(status.source, "none")
        self.assertEqual(status.exe_path, "")
        self.assertFalse(status.local_api_reachable)
        self.assertFalse(status.running)

    def test_profile_prefs_and_extensions_are_read_only(self):
        data_dir = self.tmp / "Data" / "Zotero"
        data_dir.mkdir(parents=True)
        (data_dir / "zotero.sqlite").write_bytes(b"SQLite format 3\x00")
        base = self.tmp / "Data" / "Papers"
        base.mkdir()
        appdata = make_appdata(self.tmp, data_dir, base=str(base), local_api=True)
        prefs = appdata / "Zotero" / "Zotero" / "Profiles" / "abcd1234.default" / "prefs.js"
        before = (_sha(prefs), prefs.stat().st_mtime_ns)

        status = detect_zotero(PortableConfig(), reg_reader=FakeRegistry(),
                               appdata_dir=appdata,
                               http_get=lambda url, timeout: (0, ""))
        self.assertEqual(Path(status.data_dir), data_dir)
        self.assertEqual(Path(status.sqlite_path), data_dir / "zotero.sqlite")
        self.assertTrue(status.sqlite_exists)
        self.assertTrue(status.local_api_enabled)
        self.assertEqual(Path(status.base_attachment_path), base)
        self.assertEqual(Path(status.profile_dir).name, "abcd1234.default")
        self.assertEqual([entry["name"] for entry in status.addons],
                         ["Better BibTeX", "ZotMoov", "Zotero"])
        self.assertEqual((_sha(prefs), prefs.stat().st_mtime_ns), before,
                         "prefs.js 必须字节零变化")

    def test_the_default_data_dir_is_derived_from_appdata(self):
        appdata = self.tmp / "AppData" / "Roaming"
        profile = appdata / "Zotero" / "Zotero" / "Profiles" / "p.default"
        profile.mkdir(parents=True)
        _write(appdata / "Zotero" / "Zotero" / "profiles.ini",
               "[Profile0]\nName=default\nIsRelative=1\nPath=Profiles/p.default\n")
        _write(profile / "prefs.js",
               'user_pref("extensions.zotero.useDataDir", false);\n')
        status = detect_zotero(PortableConfig(), reg_reader=FakeRegistry(),
                               appdata_dir=appdata,
                               http_get=lambda url, timeout: (0, ""))
        self.assertEqual(Path(status.data_dir), self.tmp / "Zotero")
        self.assertFalse(status.local_api_enabled)

    def test_the_data_dir_override_beats_prefs(self):
        data_dir = self.tmp / "Data" / "Zotero"
        data_dir.mkdir(parents=True)
        appdata = make_appdata(self.tmp, data_dir)
        override = self.tmp / "Other" / "Zotero"
        override.mkdir(parents=True)
        config = PortableConfig(zotero_data_dir=str(override))
        status = detect_zotero(config, reg_reader=FakeRegistry(), appdata_dir=appdata,
                               http_get=lambda url, timeout: (0, ""))
        self.assertEqual(Path(status.data_dir), override)
        self.assertEqual(status.data_dir_override, str(override))
        self.assertFalse(status.sqlite_exists)

    def test_profiles_ini_prefers_the_default_flag(self):
        root = self.tmp / "prof"
        root.mkdir()
        (root / "a.default").mkdir()
        (root / "b.default").mkdir()
        _write(root / "profiles.ini",
               "[Profile1]\nName=default\nIsRelative=1\nPath=a.default\n\n"
               "[Profile0]\nName=work\nIsRelative=1\nPath=b.default\nDefault=1\n")
        picked = read_profiles_ini(root / "profiles.ini")
        self.assertEqual(Path(picked["profile_dir"]), root / "b.default")

    def test_prefs_parsing_is_tolerant(self):
        parsed = parse_prefs_js('user_pref("a", true);\n'
                                'user_pref("b", 42);\n'
                                'user_pref("c", "x\\\\y");\n'
                                'garbage line\n'
                                'user_pref("d", false);\n')
        self.assertEqual(parsed["a"], True)
        self.assertEqual(parsed["b"], 42)
        self.assertEqual(parsed["c"], "x\\y")
        self.assertEqual(parsed["d"], False)

    def test_the_loopback_probe_is_short_and_only_asks_once_when_dead(self):
        calls = []

        def http_get(url, timeout):
            calls.append((url, timeout))
            raise OSError("connection refused")

        status = detect_zotero(PortableConfig(), reg_reader=FakeRegistry(),
                               appdata_dir=self.tmp / "none", http_get=http_get)
        self.assertFalse(status.running)
        self.assertFalse(status.local_api_reachable)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], ZOTERO_BASE_URL + CONNECTOR_PING_PATH)
        self.assertLessEqual(calls[0][1], 0.5, "探活超时必须 ≤0.5s")

    def test_the_local_api_is_only_probed_when_enabled(self):
        data_dir = self.tmp / "Data" / "Zotero"
        data_dir.mkdir(parents=True)
        appdata = make_appdata(self.tmp, data_dir, local_api=True)
        calls = []

        def http_get(url, timeout):
            calls.append(url)
            return 200, "[]"

        status = detect_zotero(PortableConfig(), reg_reader=FakeRegistry(),
                               appdata_dir=appdata, http_get=http_get)
        self.assertTrue(status.running)
        self.assertTrue(status.local_api_reachable)
        self.assertTrue(any("/api/users/0/items" in url for url in calls))

        calls.clear()
        appdata_off = make_appdata(self.tmp / "off", data_dir, local_api=False)
        status = detect_zotero(PortableConfig(), reg_reader=FakeRegistry(),
                               appdata_dir=appdata_off, http_get=http_get)
        self.assertTrue(status.running)
        self.assertFalse(status.local_api_reachable)
        self.assertEqual(len(calls), 1, "未启用 Local API 时不该多探一次")


# --------------------------------------------------------------------------- #
# 2. 只读快照索引
# --------------------------------------------------------------------------- #
class SnapshotIndex(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "Zotero" / "zotero.sqlite"
        self.conn = make_zotero_db(self.db_path)
        self.addCleanup(self.conn.close)
        self.temp_root = self.tmp / "portable" / "temp"
        self.temp_root.mkdir(parents=True)

    def test_the_wal_rows_are_visible_and_the_originals_are_untouched(self):
        before = {
            "db": (_sha(self.db_path), self.db_path.stat().st_mtime_ns),
            "size": self.db_path.stat().st_size,
        }
        self.assertTrue(Path(str(self.db_path) + "-wal").is_file(),
                        "夹具必须先造出未 checkpoint 的 WAL")

        index = read_zotero_index(zotero_status_for(self.db_path), self.temp_root)

        self.assertEqual(index.source, "sqlite")
        self.assertEqual(index.total, 2, "deletedItems 与附件/笔记必须被排除")
        self.assertEqual({item.item_key for item in index.items},
                         {"AAAA1111", "BBBB2222"})
        self.assertEqual((_sha(self.db_path), self.db_path.stat().st_mtime_ns), before["db"])
        self.assertEqual(self.db_path.stat().st_size, before["size"])

    def test_identity_and_collections_are_exposed(self):
        index = read_zotero_index(zotero_status_for(self.db_path), self.temp_root)
        english = index.by_doi["10.1000/j.abc"]
        self.assertEqual(english.title, TITLE_EN)
        self.assertEqual(english.year, 2020)
        self.assertEqual(english.authors, ["Jane Smith"])
        self.assertEqual(english.first_author_family, "Smith")
        self.assertEqual(english.collections, ["CRISPR"])
        self.assertEqual(english.select_uri, "zotero://select/library/items/AAAA1111")
        self.assertEqual(english.extra, "CSTR: 32123.14.2024.0301")

        chinese = next(item for item in index.items if item.item_key == "BBBB2222")
        self.assertIsNone(chinese.doi)
        self.assertEqual(chinese.title, TITLE_CN)
        self.assertEqual(chinese.authors, ["张三"])
        self.assertEqual(chinese.first_author_family, "张三")
        expected = compute_work_fingerprint(title=TITLE_CN,
                                            first_author_family="张三", year=2024)
        self.assertIn(expected, index.by_fingerprint)
        self.assertIs(index.by_fingerprint[expected], chinese)

    def test_collection_tree_and_counts(self):
        index = read_zotero_index(zotero_status_for(self.db_path), self.temp_root)
        self.assertEqual([item.name for item in index.collections], ["CRISPR", "方法"])
        crispr = next(item for item in index.collections if item.key == "COLL0001")
        child = next(item for item in index.collections if item.key == "COLL0002")
        self.assertEqual(crispr.item_count, 1)
        self.assertEqual(child.parent_key, "COLL0001")

    def test_the_snapshot_directory_is_always_removed(self):
        read_zotero_index(zotero_status_for(self.db_path), self.temp_root)
        self.assertEqual(list(self.temp_root.iterdir()), [],
                         "临时快照必须零残留（原库副本不可留在 temp 里）")

    def test_a_broken_snapshot_is_cleaned_up_too(self):
        broken_dir = self.tmp / "Broken"
        broken_dir.mkdir()
        broken = broken_dir / "zotero.sqlite"
        broken.write_bytes(b"this is definitely not a sqlite database" * 4)
        with self.assertRaises(ZoteroError) as caught:
            read_zotero_index(zotero_status_for(broken), self.temp_root)
        self.assertIn(caught.exception.code, ("E_ZOTERO_SQLITE", "E_ZOTERO_SNAPSHOT"))
        self.assertEqual(list(self.temp_root.iterdir()), [])

    def test_no_index_without_a_database_or_a_running_zotero(self):
        status = zotero_status_for(self.db_path)
        status.sqlite_path = str(self.tmp / "absent" / "zotero.sqlite")
        with self.assertRaises(ZoteroError) as caught:
            read_zotero_index(status, self.temp_root)
        self.assertEqual(caught.exception.code, "E_ZOTERO_NO_INDEX")

    def test_the_service_caches_by_path_mtime_and_size(self):
        service = ZoteroService(self.tmp / "portable", PortableConfig())
        status = zotero_status_for(self.db_path)
        with mock.patch.object(zotero_module, "read_zotero_index",
                               wraps=zotero_module.read_zotero_index) as spy:
            first = service.index(status=status)
            second = service.index(status=status)
        self.assertIs(first, second)
        self.assertEqual(spy.call_count, 1, "同样的 (path, mtime, size) 不该二次拷贝")

        with self.conn:  # 让 mtime/size 变化
            self.conn.execute("INSERT INTO deletedItems VALUES (2)")
        os.utime(self.db_path, (time.time() + 5, time.time() + 5))
        third = service.index(status=status)
        self.assertIsNot(third, first)
        self.assertEqual(third.total, 1)

    def test_the_local_api_is_preferred_and_copies_nothing(self):
        calls = []

        def http_get(url, timeout):
            calls.append(url)
            if "/collections" in url:
                return 200, json.dumps([{"key": "COLL0001",
                                         "data": {"name": "CRISPR", "parentCollection": False}}])
            return 200, json.dumps([
                {"key": "AAAA1111", "version": 3, "data": {
                    "itemType": "journalArticle", "title": TITLE_EN, "DOI": DOI_EN,
                    "date": "2020", "creators": [{"firstName": "Jane", "lastName": "Smith"}],
                    "collections": ["COLL0001"]}},
                {"key": "ZZZZ9999", "version": 4, "data": {
                    "itemType": "note", "note": "<p>x</p>"}},
            ])

        status = zotero_status_for(self.db_path, running=True, local_api=True)
        with mock.patch.object(zotero_module.shutil, "copy2",
                               side_effect=AssertionError("不该复制 zotero.sqlite")):
            index = read_zotero_index(status, self.temp_root, http_get=http_get)
        self.assertEqual(index.source, "local_api")
        self.assertEqual(index.total, 1, "local API 的 note 也必须被排除")
        self.assertEqual(index.by_doi[DOI_EN].collections, ["CRISPR"])
        self.assertEqual(index.collections[0].name, "CRISPR")
        self.assertEqual(list(self.temp_root.iterdir()), [])

    def test_a_dead_local_api_falls_back_to_the_snapshot(self):
        def http_get(url, timeout):
            raise OSError("refused")

        status = zotero_status_for(self.db_path, running=True, local_api=True)
        index = read_zotero_index(status, self.temp_root, http_get=http_get)
        self.assertEqual(index.source, "sqlite")
        self.assertEqual(index.total, 2)


# --------------------------------------------------------------------------- #
# 3. baseAttachmentPath 体检
# --------------------------------------------------------------------------- #
class BaseAttachmentAudit(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_unset_is_an_advisory(self):
        result = check_base_attachment_alignment(ZoteroStatus(), [self.tmp / "lib"])
        self.assertIsNone(result["aligned"])
        self.assertEqual(result["code"], "ZOTERO_BASE_ATTACHMENT_UNSET")
        self.assertIn("链接附件的根目录", result["message"])
        self.assertTrue(result["read_only"])

    def test_a_missing_directory_is_not_aligned(self):
        base = self.tmp / "gone"
        status = ZoteroStatus(base_attachment_path=str(base))
        result = check_base_attachment_alignment(status, [self.tmp])
        self.assertFalse(result["aligned"])
        self.assertEqual(result["code"], "ZOTERO_BASE_ATTACHMENT_MISSING")

    def test_the_same_tree_is_aligned(self):
        base = self.tmp / "drive" / "papers"
        base.mkdir(parents=True)
        status = ZoteroStatus(base_attachment_path=str(base))
        for roots in ([base], [base / "ecology"], [base.parent]):
            with self.subTest(roots=roots):
                result = check_base_attachment_alignment(status, roots)
                self.assertTrue(result["aligned"], result)
                self.assertEqual(result["code"], "ZOTERO_BASE_ATTACHMENT_ALIGNED")

    def test_a_different_parent_is_misaligned(self):
        base = self.tmp / "a" / "attachments"
        library = self.tmp / "b" / "papers"
        base.mkdir(parents=True)
        library.mkdir(parents=True)
        status = ZoteroStatus(base_attachment_path=str(base))
        result = check_base_attachment_alignment(status, [library])
        self.assertFalse(result["aligned"])
        self.assertEqual(result["code"], "ZOTERO_BASE_ATTACHMENT_MISALIGNED")
        self.assertIn("断链", result["message"])
        self.assertIn("只体检", result["message"])

    def test_no_library_is_neither_yes_nor_no(self):
        base = self.tmp / "drive"
        base.mkdir()
        status = ZoteroStatus(base_attachment_path=str(base))
        result = check_base_attachment_alignment(status, [])
        self.assertIsNone(result["aligned"])
        self.assertEqual(result["code"], "ZOTERO_NO_LIBRARY")


# --------------------------------------------------------------------------- #
# 4. 增量导出
# --------------------------------------------------------------------------- #
class Export(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "portable"
        init_portable_root(self.root)
        self.pdf_en = self.tmp / "library" / "Smith - 2020 - Genome editing.pdf"
        self.pdf_cn = self.tmp / "library" / "张三 - 2024 - 基因编辑.pdf"
        for path in (self.pdf_en, self.pdf_cn):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"%PDF-1.4\n")
        self.works = [
            work(work_id=1, doi=DOI_EN, title=TITLE_EN, authors=["Jane Smith"],
                 first_author_family="Smith", year=2020, journal="J. Crops",
                 abstract="A 100% real abstract", language="en",
                 landing_url="https://doi.org/" + DOI_EN,
                 pdf_path=str(self.pdf_en)),
            work(work_id=2, title=TITLE_CN, authors=["张三", "李四"],
                 first_author_family="张三", year=2024, journal="中国农业科学",
                 abstract="综述", language="zh", external_ids={"cnki_id": "CNKI20240301"},
                 pdf_path=str(self.pdf_cn)),
            work(work_id=3, doi="10.1000/missing", title="No PDF here",
                 authors=["Ann Lee"], first_author_family="Lee", year=2019,
                 pdf_path=str(self.tmp / "library" / "gone.pdf")),
        ]

    def _index(self, **kwargs) -> ZoteroIndex:
        index = ZoteroIndex()
        if kwargs.get("with_doi"):
            index.by_doi[DOI_EN] = ZoteroItem(1, "AAAA1111", "journalArticle",
                                              title=TITLE_EN, doi=DOI_EN)
        if kwargs.get("with_cn"):
            fingerprint = compute_work_fingerprint(title=TITLE_CN,
                                                   first_author_family="张三", year=2024)
            index.by_fingerprint[fingerprint] = ZoteroItem(
                2, "BBBB2222", "journalArticle", title=TITLE_CN, year=2024)
        return index

    def test_incremental_skips_what_zotero_already_has(self):
        result = export_works_for_zotero(
            self.works, portable_root=self.root, library_id="lib-a",
            zotero_index=self._index(with_doi=True, with_cn=True))
        self.assertEqual(result["exported"], 1)
        self.assertEqual(result["skipped_existing"], 2)
        self.assertEqual(result["total_candidates"], 3)
        self.assertEqual(result["with_pdf"], 0, "剩下那篇本来就没有本地 PDF")
        text = Path(result["output_path"]).read_text(encoding="utf-8")
        self.assertIn("No PDF here", text)
        self.assertNotIn(TITLE_CN, text)

    def test_a_full_export_keeps_everything(self):
        result = export_works_for_zotero(
            self.works, portable_root=self.root, library_id="lib-a",
            incremental_only=False, zotero_index=self._index(with_doi=True))
        self.assertEqual(result["exported"], 3)
        self.assertEqual(result["skipped_existing"], 0)
        self.assertEqual(result["with_pdf"], 2)

    def test_biblatex_carries_both_scripts_and_the_chinese_ids(self):
        result = export_works_for_zotero(self.works, portable_root=self.root,
                                         library_id="lib-a", incremental_only=False)
        text = Path(result["output_path"]).read_text(encoding="utf-8")
        self.assertTrue(text.startswith("@article{"), text[:60])
        self.assertIn("title = {{%s}}" % TITLE_EN, text)
        self.assertIn("title = {{%s}}" % TITLE_CN, text)
        self.assertIn("author = {Smith, Jane}", text)
        self.assertIn("author = {张三 and 李四}", text, "中文作者必须保持原序")
        self.assertIn("date = {2024}", text)
        self.assertIn("journaltitle = {中国农业科学}", text)
        self.assertIn("doi = {%s}" % DOI_EN, text)
        self.assertIn("langid = {chinese}", text)
        self.assertIn("langid = {english}", text)
        self.assertIn("note = {CNKI: CNKI20240301}", text)
        self.assertIn("abstract = {A 100\\% real abstract}", text, "% 必须转义")
        self.assertIn("file = {Full Text PDF:", text)
        self.assertEqual(Path(result["output_path"]).suffix, ".bib")
        self.assertEqual(Path(result["output_path"]).parent, self.root / "reports")

    def test_windows_paths_are_escaped_the_biblatex_way(self):
        field = zotero_module._bib_file_field("D:/papers/a b;c.pdf")
        self.assertEqual(field,
                         r"file = {Full Text PDF:D\:/papers/a b\;c.pdf:application/pdf}")

    def test_ris_uses_a_file_uri_that_survives_spaces_and_cjk(self):
        result = export_works_for_zotero(self.works, portable_root=self.root,
                                         library_id="lib-a", fmt="ris",
                                         incremental_only=False)
        text = Path(result["output_path"]).read_text(encoding="utf-8")
        self.assertIn("TY  - JOUR", text)
        self.assertIn("AU  - 张三", text)
        self.assertIn("AU  - 李四", text)
        self.assertIn("PY  - 2024", text)
        self.assertIn("DO  - %s" % DOI_EN, text)
        self.assertIn("N1  - CNKI: CNKI20240301", text)
        self.assertIn("LA  - CHI", text)
        self.assertIn("LA  - ENG", text)
        uri = self.pdf_cn.resolve().as_uri()
        self.assertIn("L1  - %s" % uri, text)
        self.assertIn("%E5%9F%BA", uri, "中文路径必须百分号编码")
        self.assertIn("ER  - ", text)
        self.assertEqual(Path(result["output_path"]).suffix, ".ris")

    def test_the_file_is_utf8_and_has_no_bom(self):
        result = export_works_for_zotero(self.works, portable_root=self.root,
                                         library_id="lib-a", incremental_only=False)
        raw = Path(result["output_path"]).read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "BibTeX 读到 BOM 会炸")
        raw.decode("utf-8")

    def test_citation_keys_are_ascii_and_unique(self):
        duplicate = [work(work_id=10, title="A", authors=["张三"], year=2024),
                     work(work_id=11, title="B", authors=["张三"], year=2024)]
        keys = [zotero_module.citation_key(item) for item in duplicate]
        self.assertEqual(len(set(keys)), 2, "同名同年必须靠摘要位区分")
        for key in keys:
            self.assertTrue(key.isascii() and key.isalnum() or "_" in key, key)
            self.assertRegex(key, r"^[A-Za-z]+[0-9]{4}_[0-9a-f]{6}$")

    def test_an_explicit_output_path_and_format_validation(self):
        target = self.tmp / "custom" / "mine.ris"
        result = export_works_for_zotero(self.works, portable_root=self.root,
                                         library_id="lib-a", fmt="ris",
                                         output_path=target, incremental_only=False)
        self.assertEqual(Path(result["output_path"]), target)
        self.assertTrue(target.is_file())
        with self.assertRaises(ZoteroError) as caught:
            export_works_for_zotero(self.works, portable_root=self.root,
                                    library_id="lib-a", fmt="xml")
        self.assertEqual(caught.exception.code, "E_ZOTERO_FORMAT")

    def test_an_empty_export_still_writes_a_valid_empty_file(self):
        result = export_works_for_zotero([], portable_root=self.root, library_id="lib-a")
        self.assertEqual(result["exported"], 0)
        self.assertTrue(Path(result["output_path"]).is_file())
        self.assertEqual(Path(result["output_path"]).read_text(encoding="utf-8"), "")


# --------------------------------------------------------------------------- #
# 5. 实时直推
# --------------------------------------------------------------------------- #
class LivePush(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.pdf = self.tmp / "papers" / "张三 - 2024 - 基因编辑.pdf"
        self.pdf.parent.mkdir(parents=True)
        self.pdf.write_bytes(b"%PDF-1.4\n")
        self.works = [
            work(work_id=1, title=TITLE_CN, authors=["张三", "李四"], year=2024,
                 journal="中国农业科学", external_ids={"cstr": "32123.14.2024.0301"},
                 language="zh", pdf_path=str(self.pdf)),
            work(work_id=2, doi=DOI_EN, title=TITLE_EN, authors=["Jane Smith"],
                 year=2020, language="en"),
        ]

    def _capture(self):
        captured = {}

        def http_post(url, body, headers, timeout):
            captured["url"] = url
            captured["body"] = json.loads(body.decode("utf-8"))
            captured["headers"] = dict(headers)
            captured["timeout"] = timeout
            return 201, ""

        return captured, http_post

    def test_a_small_batch_reaches_the_connector_endpoint(self):
        captured, http_post = self._capture()
        result = push_works_to_zotero(self.works,
                                      ZoteroStatus(running=True), http_post=http_post)
        self.assertEqual(result["pushed"], 2)
        self.assertEqual(result["with_pdf"], 1)
        self.assertEqual(captured["url"], ZOTERO_BASE_URL + "/connector/saveItems")
        self.assertEqual(captured["headers"]["X-Zotero-Connector-API-Version"], "3")
        self.assertLessEqual(captured["timeout"], 5.0)

        items = captured["body"]["items"]
        self.assertEqual(items[0]["creators"],
                         [{"creatorType": "author", "name": "张三"},
                          {"creatorType": "author", "name": "李四"}],
                         "中文单串作者必须整体作为 name")
        self.assertEqual(items[1]["creators"],
                         [{"creatorType": "author", "firstName": "Jane",
                           "lastName": "Smith"}])
        self.assertEqual(items[0]["attachments"][0]["path"], str(self.pdf))
        self.assertEqual(items[0]["extra"], "CSTR: 32123.14.2024.0301")
        self.assertNotIn("attachments", items[1])

    def test_zotero_must_be_running(self):
        with self.assertRaises(ZoteroError) as caught:
            push_works_to_zotero(self.works, ZoteroStatus(running=False),
                                 http_post=lambda *args: (201, ""))
        self.assertEqual(caught.exception.code, "E_ZOTERO_NOT_RUNNING")
        self.assertIn("Zotero", caught.exception.detail)

    def test_more_than_fifty_items_is_refused_with_a_bib_hint(self):
        many = [work(work_id=index, title="P%d" % index) for index in range(51)]
        with self.assertRaises(ZoteroError) as caught:
            push_works_to_zotero(many, ZoteroStatus(running=True),
                                 http_post=lambda *args: (201, ""))
        self.assertEqual(caught.exception.code, "E_ZOTERO_PUSH_LIMIT")
        self.assertIn("BibLaTeX", caught.exception.detail)
        self.assertEqual(MAX_LIVE_PUSH_ITEMS, 50)
        # 恰好 50 篇是允许的
        result = push_works_to_zotero(many[:50], ZoteroStatus(running=True),
                                      http_post=lambda *args: (201, ""))
        self.assertEqual(result["pushed"], 50)

    def test_a_rejected_post_is_reported_not_swallowed(self):
        with self.assertRaises(ZoteroError) as caught:
            push_works_to_zotero(self.works, ZoteroStatus(running=True),
                                 http_post=lambda *args: (500, "boom"))
        self.assertEqual(caught.exception.code, "E_ZOTERO_PUSH_FAILED")
        self.assertIn("500", caught.exception.detail)

    def test_an_empty_batch_posts_nothing(self):
        calls = []
        result = push_works_to_zotero([], ZoteroStatus(running=True),
                                      http_post=lambda *args: calls.append(args) or (201, ""))
        self.assertEqual(result["pushed"], 0)
        self.assertEqual(calls, [])

    def test_launch_is_detached_and_idempotent(self):
        exe = self.tmp / "Zotero" / "zotero.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"MZ")
        started = []
        status = ZoteroStatus(installed=True, exe_path=str(exe), source="registry")
        result = launch_zotero(status, launcher=lambda path: started.append(path) or
                               type("P", (), {"pid": 4321})())
        self.assertTrue(result["ok"])
        self.assertFalse(result["already_running"])
        self.assertEqual(started, [str(exe)])
        self.assertEqual(result["pid"], 4321)

        again = launch_zotero(ZoteroStatus(running=True, exe_path=str(exe)),
                              launcher=lambda path: started.append(path))
        self.assertTrue(again["already_running"])
        self.assertEqual(len(started), 1)

        with self.assertRaises(ZoteroError) as caught:
            launch_zotero(ZoteroStatus(), launcher=started.append)
        self.assertEqual(caught.exception.code, "E_ZOTERO_NOT_FOUND")


# --------------------------------------------------------------------------- #
# 6. 匹配
# --------------------------------------------------------------------------- #
class Matching(unittest.TestCase):
    def test_doi_then_fingerprint(self):
        english = ZoteroItem(1, "AAAA1111", "journalArticle", title=TITLE_EN,
                             doi=DOI_EN)
        chinese = ZoteroItem(2, "BBBB2222", "journalArticle", title=TITLE_CN,
                             year=2024, collections=["CRISPR"])
        index = ZoteroIndex(items=[english, chinese],
                            by_doi={DOI_EN: english},
                            by_fingerprint={compute_work_fingerprint(
                                title=TITLE_CN, first_author_family="张三",
                                year=2024): chinese})
        works = [work(work_id=1, doi=DOI_EN.upper()),
                 work(work_id=2, title=TITLE_CN, first_author_family="张三", year=2024),
                 work(work_id=3, title="Not in Zotero", year=2001)]
        matched = match_works_to_zotero(works, index)
        self.assertEqual(set(matched), {"1", "2"})
        self.assertEqual(matched["1"]["item_key"], "AAAA1111")
        self.assertEqual(matched["1"]["select_uri"],
                         "zotero://select/library/items/AAAA1111")
        self.assertEqual(matched["2"]["collections"], ["CRISPR"])


# --------------------------------------------------------------------------- #
# 7. HTTP 与 CLI
# --------------------------------------------------------------------------- #
def _app_key(name: str):
    from litman.server import app as app_module  # noqa: PLC0415

    return getattr(app_module, name.upper())


class HttpSandbox(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "portable"
        self.web = self.tmp / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text(
            '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
            '</head><body><div id="root"></div></body></html>', encoding="utf-8")
        init_portable_root(self.root)

        self.library = self.tmp / "library"
        self.library.mkdir()
        self.pdf = self.library / "Smith - 2020 - Genome editing.pdf"
        self.pdf_cn = self.library / "张三 - 2024 - 基因编辑.pdf"
        self.pdf_new = self.library / "Lee - 2021 - Unseen by Zotero.pdf"
        for path in (self.pdf, self.pdf_cn, self.pdf_new):
            path.write_bytes(b"%PDF-1.4\n")
        database = Database(self.root)
        database.register_library("lib-a", "A", str(self.library))
        english = database.upsert_work(doi=DOI_EN, title=TITLE_EN,
                                       first_author_family="Smith", year=2020,
                                       bib={"authors": ["Jane Smith"], "year": 2020,
                                            "journal": "J. Crops"})
        chinese = database.upsert_work(title=TITLE_CN, first_author_family="张三",
                                       year=2024, external_ids={"cnki_id": "CNKI20240301"},
                                       abstract="综述", language="zh")
        fresh = database.upsert_work(title=TITLE_NEW, first_author_family="Lee",
                                     year=2021, bib={"authors": ["Ann Lee"]})
        for work_id, path, digest in ((english, self.pdf, "a"),
                                      (chinese, self.pdf_cn, "b"),
                                      (fresh, self.pdf_new, "c")):
            file_id = database.upsert_file(library_id="lib-a", rel_path=path.name,
                                           size_bytes=path.stat().st_size,
                                           sha256=digest * 64)
            database.link_work_file(work_id, file_id, "lib-a")
        self.english_id, self.chinese_id, self.new_id = english, chinese, fresh
        database.close()

        self.zotero_dir = self.tmp / "Zotero"
        self.zconn = make_zotero_db(self.zotero_dir / "zotero.sqlite")
        self.addCleanup(self.zconn.close)
        self.appdata = make_appdata(self.tmp, self.zotero_dir, local_api=False)
        self.launched: list = []
        self.posts: list = []

    def _service(self, *, running: bool = False) -> ZoteroService:
        self.posts = []
        self.launched = []

        def http_get(url, timeout):
            return (200 if running else 0), "[]"

        def http_post(url, body, headers, timeout):
            self.posts.append((url, json.loads(body.decode("utf-8"))))
            return 201, ""

        self.launched = []
        return ZoteroService(
            self.root, PortableConfig(), reg_reader=FakeRegistry(),
            appdata_dir=self.appdata,
            http_get=lambda url, timeout: (200, "[]") if running else (_ for _ in ()).throw(OSError()),
            http_post=http_post,
            launcher=lambda path: self.launched.append(path) or
            type("P", (), {"pid": 99})())

    async def _serve(self, service=None):
        app = create_app(self.root, self.web, zotero_service=service or self._service())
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


class ZoteroHttp(HttpSandbox):
    async def test_status_reports_detection_and_the_alignment_audit(self):
        _app, client = await self._serve()
        response = await client.get("/api/zotero/status", headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["installed"] is False or payload["installed"] is True)
        self.assertEqual(payload["sqlite_path"], str(self.zotero_dir / "zotero.sqlite"))
        self.assertTrue(payload["sqlite_exists"])
        self.assertEqual(payload["alignment"]["code"],
                         "ZOTERO_BASE_ATTACHMENT_UNSET")
        self.assertEqual(payload["anchor"], "zotero-setup")

    async def test_status_counts_read_the_snapshot_on_demand(self):
        _app, client = await self._serve()
        response = await client.get("/api/zotero/status?include_counts=1",
                                    headers=self.headers)
        payload = await response.json()
        self.assertEqual(payload["counts"]["items"], 2)
        self.assertEqual(payload["counts"]["collections"], 2)
        self.assertEqual(list((self.root / "temp").iterdir()), [],
                         "读数之后临时快照必须清空")

    async def test_matches_map_litman_works_to_zotero_items(self):
        _app, client = await self._serve()
        response = await client.get("/api/zotero/matches?library_id=lib-a",
                                    headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["works_total"], 3)
        matched = payload["matches"]
        self.assertIn(str(self.english_id), matched)
        self.assertEqual(matched[str(self.english_id)]["item_key"], "AAAA1111")
        self.assertIn(str(self.chinese_id), matched, "无 DOI 的中文必须靠指纹匹配")

    async def test_matches_requires_a_library(self):
        _app, client = await self._serve()
        response = await client.get("/api/zotero/matches", headers=self.headers)
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "E_LIBRARY_MISSING")

    async def test_export_writes_a_bib_file_in_reports(self):
        _app, client = await self._serve()
        response = await client.post("/api/zotero/export",
                                     json={"library_id": "lib-a", "format": "bib",
                                           "incremental_only": False},
                                     headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertEqual(payload["exported"], 3)
        path = Path(payload["output_path"])
        self.assertEqual(path.parent, self.root / "reports")
        self.assertTrue(path.is_file())
        text = path.read_text(encoding="utf-8")
        self.assertIn(TITLE_EN, text)
        self.assertIn(TITLE_CN, text)
        self.assertIn("file = {Full Text PDF:", text, "存在的 PDF 必须带上")

    async def test_export_defaults_to_incremental(self):
        _app, client = await self._serve()
        response = await client.post("/api/zotero/export",
                                     json={"library_id": "lib-a"}, headers=self.headers)
        payload = await response.json()
        self.assertEqual(payload["format"], "bib")
        self.assertEqual(payload["skipped_existing"], 2,
                         "Zotero 里已有的 DOI 与中文指纹都要跳过")
        self.assertEqual(payload["exported"], 1)
        text = Path(payload["output_path"]).read_text(encoding="utf-8")
        self.assertIn(TITLE_NEW, text)

    async def test_export_can_be_scoped_to_selected_works(self):
        _app, client = await self._serve()
        response = await client.post(
            "/api/zotero/export",
            json={"library_id": "lib-a", "work_ids": [self.chinese_id],
                  "format": "ris", "incremental_only": False},
            headers=self.headers)
        payload = await response.json()
        self.assertEqual(payload["exported"], 1)
        text = Path(payload["output_path"]).read_text(encoding="utf-8")
        self.assertIn(TITLE_CN, text)
        self.assertNotIn(TITLE_EN, text)

    async def test_push_is_refused_while_zotero_is_closed(self):
        _app, client = await self._serve()
        response = await client.post(
            "/api/zotero/push",
            json={"library_id": "lib-a", "work_ids": [self.english_id]},
            headers=self.headers)
        self.assertEqual(response.status, 409)
        self.assertEqual((await response.json())["error"], "E_ZOTERO_NOT_RUNNING")

    async def test_push_requires_a_selection(self):
        _app, client = await self._serve()
        response = await client.post("/api/zotero/push", json={"library_id": "lib-a"},
                                     headers=self.headers)
        self.assertEqual(response.status, 400)
        self.assertEqual((await response.json())["error"], "E_ZOTERO_NO_SELECTION")

    async def test_launch_starts_the_detected_executable(self):
        exe = self.tmp / "ProgramFiles" / "Zotero" / "zotero.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        service = ZoteroService(
            self.root, PortableConfig(), reg_reader=registry_with(exe),
            appdata_dir=self.appdata,
            http_get=lambda url, timeout: (_ for _ in ()).throw(OSError()),
            launcher=lambda path: self.launched.append(path) or
            type("P", (), {"pid": 7})())
        _app, client = await self._serve(service)
        response = await client.post("/api/zotero/launch", json={}, headers=self.headers)
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertFalse(payload["already_running"])
        self.assertEqual(self.launched, [str(exe)])

    async def test_diagnostics_carry_a_read_only_zotero_block(self):
        exe = self.tmp / "ProgramFiles" / "Zotero" / "zotero.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"MZ")
        service = ZoteroService(self.root, PortableConfig(),
                                reg_reader=registry_with(exe), appdata_dir=self.appdata,
                                http_get=lambda url, timeout: (0, ""))
        _app, client = await self._serve(service)
        with mock.patch.object(zotero_module.shutil, "copy2",
                               side_effect=AssertionError("诊断不得复制 zotero.sqlite")):
            response = await client.get("/api/diagnostics", headers=self.headers)
        payload = await response.json()
        self.assertEqual(response.status, 200)
        self.assertIn("zotero", payload)
        self.assertTrue(payload["zotero"]["installed"])
        self.assertEqual(payload["zotero"]["anchor"], "zotero-setup")
        self.assertIn("alignment", payload["zotero"])
        # 既有字段一个都不能丢
        for key in ("grobid", "codebuddy", "bundled_skills", "sources", "db",
                    "suggested_paths", "agents"):
            self.assertIn(key, payload)


class ZoteroCli(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.root = self.tmp / "portable"
        init_portable_root(self.root)
        self.library = self.tmp / "library"
        self.library.mkdir()
        self.pdf = self.library / "Smith - 2020 - Genome editing.pdf"
        self.pdf.write_bytes(b"%PDF-1.4\n")
        database = Database(self.root)
        database.register_library("lib-a", "A", str(self.library))
        work_id = database.upsert_work(doi=DOI_EN, title=TITLE_EN,
                                       first_author_family="Smith", year=2020,
                                       bib={"authors": ["Jane Smith"]})
        file_id = database.upsert_file(library_id="lib-a", rel_path=self.pdf.name,
                                       size_bytes=self.pdf.stat().st_size,
                                       sha256="d" * 64)
        database.link_work_file(work_id, file_id, "lib-a")
        database.close()

    def invoke(self, argv):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = cli.main(list(argv))
        return code, json.loads(stream.getvalue())

    def test_zotero_status_is_a_read_only_report(self):
        code, payload = self.invoke(["zotero-status", "--portable-root", str(self.root),
                                     "--json"])
        self.assertEqual(code, cli.EXIT_OK, payload)
        self.assertTrue(payload["ok"])
        self.assertIn("alignment", payload)
        self.assertEqual(payload["anchor"], "zotero-setup")
        for key in ("installed", "exe_path", "source", "data_dir", "sqlite_path",
                    "running", "local_api_reachable", "addons"):
            self.assertIn(key, payload)

    def test_zotero_export_writes_the_file_and_reports_counts(self):
        output = self.tmp / "out" / "lib.bib"
        code, payload = self.invoke([
            "zotero-export", "--portable-root", str(self.root), "--library", "lib-a",
            "--all", "--output", str(output), "--json"])
        self.assertEqual(code, cli.EXIT_OK, payload)
        self.assertEqual(payload["exported"], 1)
        self.assertTrue(output.is_file())
        self.assertIn(TITLE_EN, output.read_text(encoding="utf-8"))

    def test_zotero_export_rejects_an_unknown_library(self):
        code, payload = self.invoke([
            "zotero-export", "--portable-root", str(self.root), "--library", "ghost",
            "--json"])
        self.assertEqual(code, cli.EXIT_INVALID)
        self.assertEqual(payload["error"], "E_LIBRARY_MISSING")


# --------------------------------------------------------------------------- #
# 8. 配置兼容
# --------------------------------------------------------------------------- #
class ConfigCompat(unittest.TestCase):
    def test_the_two_fields_default_to_empty(self):
        config = PortableConfig()
        self.assertEqual(config.zotero_exe_path, "")
        self.assertEqual(config.zotero_data_dir, "")
        self.assertIn("zotero_exe_path", config.to_dict())
        self.assertIn("zotero_data_dir", config.to_dict())

    def test_an_old_settings_file_still_loads(self):
        legacy = {"ui_theme": "nord", "campus_chrome_port": 9333}
        config = PortableConfig.from_dict(legacy)
        self.assertEqual(config.zotero_exe_path, "")
        self.assertEqual(config.zotero_data_dir, "")
        self.assertEqual(config.ui_theme, "nord")

    def test_overrides_round_trip(self):
        config = PortableConfig.from_dict({"zotero_exe_path": "  C:/Zotero/zotero.exe  ",
                                           "zotero_data_dir": "C:/ZoteroData"})
        self.assertEqual(config.zotero_exe_path, "C:/Zotero/zotero.exe", "两端空白要剥掉")
        self.assertEqual(config.to_dict()["zotero_data_dir"], "C:/ZoteroData")

    def test_the_ui_setting_whitelist_accepts_them(self):
        from litman.server import app as app_module

        self.assertIn("zotero_exe_path", app_module.UI_SETTING_KEYS)
        self.assertIn("zotero_data_dir", app_module.UI_SETTING_KEYS)


class NoPersonalPaths(unittest.TestCase):
    """本波新增/修改的仓库文件里不得出现开发机真实路径。"""

    FILES = (
        SRC / "litman" / "integrations" / "__init__.py",
        SRC / "litman" / "integrations" / "zotero.py",
        SRC / "litman" / "server" / "zotero_api.py",
        SRC / "litman" / "portable.py",
        SRC / "litman" / "server" / "app.py",
        SRC / "litman" / "cli.py",
        Path(__file__).resolve(),
    )

    def test_no_leaks(self):
        for path in self.FILES:
            text = path.read_text(encoding="utf-8")
            for fragment in LEAK_PATTERNS:
                with self.subTest(path=path.name, fragment=fragment):
                    self.assertNotIn(fragment, text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
