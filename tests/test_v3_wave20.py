"""V3.4 Wave 20：取消登记（删除库）、Win11 原生文件夹选择、版本号 3.4.0。

这一波只有两个功能，但两个都碰"用户的东西"，所以验收的重点不是"接口通了"，
而是**边界没有被越过去**：

1. **取消登记不是删除。** ``DELETE /api/libraries/{id}`` 只允许动数据库：库登记、
   ``files``/``work_files`` 索引行、失去全部链接的 ``works``。测试用"目录树逐文件
   字节快照"证明取消登记前后硬盘 100% 一致——文件数、大小、SHA-256、目录结构
   一个都不许变。非空库没有人工确认时必须被 409 挡住，且挡下来的时候也不许留下
   备份以外的任何痕迹。
2. **文件夹选择器必须可注入。** 任何真实对话框都会让测试挂死在一个没人点的窗口
   上。``create_app(..., folder_picker=...)`` 让整条链路 100% 离线：选中、取消、
   没有 GUI 三种结果各有一条断言；没有 token 的调用一律被拒。
3. **版本只在一处长大。** ``litman.__version__`` / ``pyproject.toml`` /
   ``ui/package.json`` 三处必须一致（Wave 20 发的是 ``3.4.0``；Wave 22 起
   这条断言改成守"三处一致 + 仍在 3.4 线"，见 ``VersionBump``）。
4. **前端契约是行为，不是观感。** 页面必须真的调用这两个接口，并且确认弹窗必须
   出现"不删硬盘文件 + 会先备份"的原话；``en.ts`` 的词条缺一条就等于英文界面
   里露出一句中文。

全程离线：没有真对话框、没有真浏览器、没有网络。
"""

from __future__ import annotations

import hashlib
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
from tests.ui_source import read_page_source  # noqa: E402

from aiohttp import ClientSession  # noqa: E402

import litman  # noqa: E402
from litman.db import Database  # noqa: E402
from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402
from litman.server import db_access  # noqa: E402
from litman.server.folder_picker import (  # noqa: E402
    FolderPickerSlot,
    FolderPickerUnavailable,
    first_selected_path,
    suggested_library_name,
    webview_folder_picker,
)

LIBRARY_PAGE = REPO / "ui" / "src" / "pages" / "LibraryPage.tsx"
UI_API = REPO / "ui" / "src" / "api.ts"
UI_EN = REPO / "ui" / "src" / "i18n" / "en.ts"

#: 每个新增的中文词条都必须在这张表里出现一次——`t()` 找不到英文时会静默回退
#: 成中文，所以"漏翻"在界面上看不出来，只能靠测试盯住。
WAVE20_I18N_KEYS = (
    "选择文件夹…",
    "选择中…",
    "在系统对话框里选择库文件夹，自动填入路径与库名",
    "删除库（取消登记）",
    "从列表移除这个库的登记；绝不删除硬盘上的 PDF",
    "无法打开系统文件夹选择框（当前环境没有图形界面），请手动粘贴路径",
    "取消登记文献库",
    "不删文件",
    "库名",
    "已索引文件",
    "仅取消库登记与索引记录",
    "硬盘上的 PDF 与文件夹一个都不会被删除，也不会被移动或改名。",
    "这个库还没有索引文件：取消登记会直接移除登记，不产生数据库备份。",
    "取消登记前会自动创建一份数据库在线备份；落在子库目录下的文件会改归子库。",
    "确认后这个库会从列表消失，但文件仍在原处，可随时重新登记。",
    "处理中…",
    "确认取消登记",
    "已取消登记「{name}」· 已备份数据库 · 硬盘文件未变动",
    "已取消登记「{name}」· 硬盘文件未变动",
    "这个库仍有索引文件，已刷新计数，请再确认一次",
    "取消登记失败",
    "入库扫描或整理任务正在运行，稍等一下再试",
)


def tree_snapshot(root: Path) -> dict:
    """``{relative path: (size, sha256) | None}`` — the whole tree, byte for byte.

    Directories are recorded as ``"dir/" -> None`` so a newly created (or
    removed) folder is a difference too, not just a file.
    """
    snapshot: dict = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            snapshot[rel + "/"] = None
            continue
        snapshot[rel] = (path.stat().st_size,
                         hashlib.sha256(path.read_bytes()).hexdigest())
    return snapshot


def sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- #
# 共用：真的 loopback server，注入假的 opener 与假的文件夹选择器
# --------------------------------------------------------------------------- #


class _ServerCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.base_dir = base
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")

        self.opened: list = []
        # 文件夹选择器的替身：记录被问过什么、按测试的剧本回答。
        self.picker_calls: list = []
        self.picker_result = None
        self.picker_error: BaseException | None = None

        def _picker(initial_dir=None):
            self.picker_calls.append(initial_dir)
            if self.picker_error is not None:
                raise self.picker_error
            return self.picker_result

        from litman.server.app import start_server

        self.handle = await start_server(self.root, self.web, opener=self.opened.append,
                                         folder_picker=_picker)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()

    def headers(self) -> dict:
        return {"X-Litman-Token": self.token}

    async def call(self, method: str, path: str, *, json_body=None, params=None,
                   with_token: bool = True):
        headers = self.headers() if with_token else {}
        async with self.session.request(method, self.base + path, json=json_body,
                                        params=params, headers=headers,
                                        allow_redirects=False) as response:
            return response.status, await response.json()

    def db(self, fn):
        database = Database(self.root)
        try:
            return fn(database)
        finally:
            database.close()

    async def register(self, library_id: str, name: str, path: Path) -> dict:
        status, body = await self.call("POST", "/api/libraries", json_body={
            "id": library_id, "name": name, "path": str(path)})
        self.assertEqual(status, 201, body)
        return body["library"]

    def index_file(self, library_id: str, library_root: Path, rel: str, doi: str) -> None:
        """Write the DB rows a real Phase-A scan would have written. No disk writes."""
        target = library_root / rel
        stat = target.stat()
        digest = sha_of(target)

        def _run(database):
            work_id = database.upsert_work(
                doi=doi, kind="ARTICLE", title="Indexed %s" % rel,
                first_author_family="Li", year=2023,
                bib={"authors": ["Li"], "year": 2023, "journal": "J. Wave20"})
            file_id = database.upsert_file(
                library_id=library_id, rel_path=rel, size_bytes=stat.st_size,
                sha256=digest, mtime_ns=stat.st_mtime_ns)
            database.link_work_file(work_id, file_id, library_id, is_primary=True)

        self.db(_run)

    def cache_row(self, digest: str) -> None:
        def _run(database):
            database._conn.execute(
                "INSERT OR REPLACE INTO validation_cache (sha256, validator_version, status,"
                " page_count, has_text_layer, is_image_scan, anomalies_json, metadata_json,"
                " text_sample, checked_at) VALUES (?, 'probe-v1', 'OK', 4, 1, 0, '[]', '{}',"
                " '', '2026-01-01T00:00:00Z')", (digest,))
        self.db(_run)

    def cache_has(self, digest: str) -> bool:
        def _run(database):
            return database._conn.execute(
                "SELECT 1 FROM validation_cache WHERE sha256 = ?", (digest,)).fetchone() is not None
        return self.db(_run)

    def backups(self) -> list:
        directory = self.root / "backups"
        return sorted(directory.glob("litman-*.sqlite3")) if directory.is_dir() else []

    async def library_ids(self) -> list:
        status, body = await self.call("GET", "/api/libraries")
        self.assertEqual(status, 200, body)
        return [item["id"] for item in body["libraries"]]


# --------------------------------------------------------------------------- #
# 1. 取消登记：空库 / 非空库 / 子库改归属 / 404 / 忙
# --------------------------------------------------------------------------- #


class DeregisterLibrary(_ServerCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.library = self.base_dir / "Library Root"
        (self.library / "Sub").mkdir(parents=True)
        self.files = {
            "a.pdf": b"%PDF-1.4 alpha paper",
            "b.pdf": b"%PDF-1.4 beta paper",
            "Sub/c.pdf": b"%PDF-1.4 gamma paper",
        }
        for rel, payload in self.files.items():
            (self.library / rel).write_bytes(payload)
        (self.library / "notes.txt").write_text("not a pdf", encoding="utf-8")

    async def _indexed_library(self) -> dict:
        library = await self.register("lib-a", "Wave20 Lib", self.library)
        self.index_file("lib-a", self.library, "a.pdf", "10.1000/w20.a")
        self.index_file("lib-a", self.library, "b.pdf", "10.1000/w20.b")
        self.index_file("lib-a", self.library, "Sub/c.pdf", "10.1000/w20.c")
        return library

    async def test_empty_library_is_removed_without_a_backup(self):
        await self.register("lib-empty", "Empty Lib", self.library)
        status, body = await self.call("DELETE", "/api/libraries/lib-empty")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["library_id"], "lib-empty")
        self.assertEqual(body["removed_files"], 0)
        self.assertEqual(body["reassigned_files"], 0)
        self.assertEqual(body["backup_path"], "", "空库不该产生备份")
        self.assertFalse(body["disk_touched"])
        self.assertEqual(await self.library_ids(), [])
        self.assertEqual(self.backups(), [])

    async def test_non_empty_library_needs_a_human_confirmation(self):
        await self._indexed_library()
        before = tree_snapshot(self.library)

        status, body = await self.call("DELETE", "/api/libraries/lib-a")
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_LIBRARY_NON_EMPTY")
        self.assertEqual(body["file_count"], 3)
        self.assertEqual(body["work_count"], 3)
        self.assertEqual(body["library"]["id"], "lib-a")
        self.assertEqual(await self.library_ids(), ["lib-a"], "被拒时库必须还在")
        self.assertEqual(tree_snapshot(self.library), before, "被拒时磁盘必须一个字节不动")
        self.assertEqual(self.backups(), [], "被拒时不该留下半份备份")

    async def test_confirmed_deregistration_keeps_every_byte_on_disk(self):
        await self._indexed_library()
        # 三条索引对应三个不同的 sha；取消登记后它们都成了孤儿缓存。
        digests = [sha_of(self.library / rel) for rel in self.files]
        for digest in digests:
            self.cache_row(digest)
        before = tree_snapshot(self.library)
        before_count = sum(1 for key in before if not key.endswith("/"))

        status, body = await self.call("DELETE", "/api/libraries/lib-a",
                                       json_body={"reassign_children": True})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertEqual(body["removed_files"], 3)
        self.assertEqual(body["reassigned_files"], 0)
        self.assertEqual(body["removed_works"], 3)
        self.assertFalse(body["disk_touched"])

        # 1) 磁盘：文件数、相对路径、大小、SHA-256、目录结构全部不变。
        after = tree_snapshot(self.library)
        self.assertEqual(after, before, "取消登记改动了硬盘")
        self.assertEqual(sum(1 for key in after if not key.endswith("/")), before_count)
        for rel, payload in self.files.items():
            self.assertEqual((self.library / rel).read_bytes(), payload)

        # 2) 备份：非空库必须先备份，且备份文件真的能打开。
        backup_path = Path(body["backup_path"])
        self.assertTrue(backup_path.is_file(), "非空库取消登记前必须留下在线备份")
        self.assertGreater(backup_path.stat().st_size, 0)
        self.assertEqual(backup_path.parent, self.root / "backups")

        # 3) 数据库：登记没了，索引行与失去链接的 works 也没了。
        self.assertEqual(await self.library_ids(), [])

        def _inspect(database):
            files = database._conn.execute(
                "SELECT COUNT(*) AS n FROM files WHERE library_id = 'lib-a'").fetchone()["n"]
            links = database._conn.execute(
                "SELECT COUNT(*) AS n FROM work_files WHERE library_id = 'lib-a'").fetchone()["n"]
            works = database._conn.execute(
                "SELECT COUNT(*) AS n FROM works").fetchone()["n"]
            evidence = database._conn.execute(
                "SELECT COUNT(*) AS n FROM identity_evidence").fetchone()["n"]
            return int(files), int(links), int(works), int(evidence)

        self.assertEqual(self.db(_inspect), (0, 0, 0, 0),
                         "索引行 / 链接 / 孤立 works / 证据行都必须清干净")
        for digest in digests:
            self.assertFalse(self.cache_has(digest),
                             "没有任何文件再引用这个 sha 时，探针缓存也该回收")

    async def test_child_library_inherits_the_rows_of_the_parent(self):
        child_root = self.library / "Sub"
        await self._indexed_library()
        # 子库是后登记的、还没扫过：Sub/c.pdf 这一行此刻归父库所有。
        await self.register("lib-child", "Child Lib", child_root)
        before = tree_snapshot(self.library)

        status, body = await self.call(
            "DELETE", "/api/libraries/lib-a", params={"reassign_children": "true"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["reassigned_files"], 1, "Sub/c.pdf 应改归子库")
        self.assertEqual(body["removed_files"], 2, "父库根目录下的两行索引被丢弃")
        self.assertEqual(tree_snapshot(self.library), before, "改归属只许动数据库")

        self.assertEqual(await self.library_ids(), ["lib-child"])

        def _inspect(database):
            rows = database._conn.execute(
                "SELECT library_id, rel_path FROM files ORDER BY rel_path").fetchall()
            links = database._conn.execute(
                "SELECT work_id, library_id FROM work_files").fetchall()
            works = database._conn.execute("SELECT COUNT(*) AS n FROM works").fetchone()["n"]
            return ([dict(row) for row in rows], [dict(row) for row in links], int(works))

        files, links, works = self.db(_inspect)
        self.assertEqual(files, [{"library_id": "lib-child", "rel_path": "c.pdf"}],
                         "改归子库后 rel_path 必须相对子库根重算")
        self.assertEqual([item["library_id"] for item in links], ["lib-child"])
        self.assertEqual(works, 1, "另外两篇失去全部链接的文献应当消失")

    async def test_a_row_the_child_already_indexed_is_merged_not_duplicated(self):
        child_root = self.library / "Sub"
        await self._indexed_library()
        await self.register("lib-child", "Child Lib", child_root)
        # 子库自己也索引了同一份 c.pdf：父库那一行必须并进去，而不是撞 UNIQUE。
        self.index_file("lib-child", child_root, "c.pdf", "10.1000/w20.c")
        shared_digest = sha_of(child_root / "c.pdf")
        self.cache_row(shared_digest)
        # 父库根目录里再放一份与子库 c.pdf 字节相同的副本：同一个 sha 被两行共享。
        (self.library / "dup.pdf").write_bytes(self.files["Sub/c.pdf"])
        self.index_file("lib-a", self.library, "dup.pdf", "10.1000/w20.dup")
        before = tree_snapshot(self.library)

        status, body = await self.call("DELETE", "/api/libraries/lib-a",
                                       json_body={"force": True})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["merged_files"], 1, "子库已有的同一路径应合并")
        self.assertEqual(body["removed_files"], 4, "a / b / dup 三行丢弃 + c.pdf 合并")
        self.assertEqual(tree_snapshot(self.library), before, "合并只许动数据库")

        def _inspect(database):
            rows = database._conn.execute(
                "SELECT library_id, rel_path FROM files ORDER BY rel_path").fetchall()
            links = database._conn.execute(
                "SELECT COUNT(*) AS n FROM work_files WHERE library_id = 'lib-child'"
            ).fetchone()["n"]
            works = database._conn.execute("SELECT COUNT(*) AS n FROM works").fetchone()["n"]
            return ([dict(row) for row in rows], int(links), int(works))

        files, links, works = self.db(_inspect)
        self.assertEqual(files, [{"library_id": "lib-child", "rel_path": "c.pdf"}])
        self.assertEqual(links, 1, "同一篇文献 + 同一个文件只能有一条链接（合并是幂等的）")
        self.assertEqual(works, 1, "c.pdf 与 dup.pdf 指向同一篇文献，不该多出第二条")
        self.assertTrue(self.cache_has(shared_digest),
                        "仍被存活文件引用的 sha 不能从缓存里删掉")

    async def test_unknown_library_is_404(self):
        status, body = await self.call("DELETE", "/api/libraries/ghost")
        self.assertEqual(status, 404, body)
        self.assertEqual(body["error"], "E_LIBRARY_MISSING")

    async def test_force_query_flag_is_accepted_without_a_body(self):
        await self._indexed_library()
        status, body = await self.call("DELETE", "/api/libraries/lib-a",
                                       params={"force": "1"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["removed_files"], 3)
        self.assertEqual(await self.library_ids(), [])

    async def test_running_scan_blocks_deregistration(self):
        await self._indexed_library()
        before = tree_snapshot(self.library)
        db_access.set_maintenance_busy(True)
        self.addCleanup(db_access.set_maintenance_busy, False)
        try:
            status, body = await self.call("DELETE", "/api/libraries/lib-a",
                                           json_body={"force": True})
        finally:
            db_access.set_maintenance_busy(False)
        self.assertEqual(status, 409, body)
        self.assertEqual(body["error"], "E_DB_BUSY")
        self.assertEqual(await self.library_ids(), ["lib-a"])
        self.assertEqual(tree_snapshot(self.library), before)


# --------------------------------------------------------------------------- #
# 2. 原生文件夹选择
# --------------------------------------------------------------------------- #


class PickFolder(_ServerCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.picked = self.base_dir / "MicroBiology"
        self.picked.mkdir()

    async def test_selected_path_comes_back_with_a_suggested_name(self):
        self.picker_result = str(self.picked)
        status, body = await self.call("POST", "/api/system/pick-folder", json_body={})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertFalse(body["cancelled"])
        self.assertEqual(body["path"], str(self.picked))
        self.assertEqual(body["suggested_name"], "MicroBiology")
        self.assertEqual(self.picker_calls, [None], "没给初始目录就问 None")

    async def test_initial_dir_is_forwarded_to_the_picker(self):
        self.picker_result = str(self.picked)
        status, body = await self.call("POST", "/api/system/pick-folder",
                                       json_body={"initial_dir": str(self.base_dir)})
        self.assertEqual(status, 200, body)
        self.assertEqual(self.picker_calls, [str(self.base_dir)])

    async def test_cancelling_the_dialog_is_not_an_error(self):
        self.picker_result = None
        status, body = await self.call("POST", "/api/system/pick-folder", json_body={})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"])
        self.assertTrue(body["cancelled"])
        self.assertEqual(body["path"], "")

    async def test_an_empty_selection_is_treated_as_cancelled(self):
        self.picker_result = ""
        status, body = await self.call("POST", "/api/system/pick-folder", json_body={})
        self.assertEqual(status, 200, body)
        self.assertTrue(body["cancelled"])

    async def test_no_gui_reports_a_stable_code_instead_of_a_traceback(self):
        self.picker_error = FolderPickerUnavailable("no display for tkinter")
        status, body = await self.call("POST", "/api/system/pick-folder", json_body={})
        self.assertEqual(status, 501, body)
        self.assertFalse(body["ok"])
        self.assertEqual(body["error"], "E_FOLDER_PICKER_UNAVAILABLE")
        self.assertIn("no display", body["detail"])

    async def test_a_broken_picker_is_a_500_not_a_crash(self):
        self.picker_error = ValueError("boom")
        status, body = await self.call("POST", "/api/system/pick-folder", json_body={})
        self.assertEqual(status, 500, body)
        self.assertEqual(body["error"], "E_FOLDER_PICKER_FAILED")

    async def test_the_endpoint_requires_the_session_token(self):
        self.picker_result = str(self.picked)
        status, body = await self.call("POST", "/api/system/pick-folder", json_body={},
                                       with_token=False)
        # 全局中间件对"缺 token"的既定答复是 401（见 auth.py 与 M1/M3 的用例）；
        # 这里只要求它被拒绝，并且**从未**去开对话框。
        self.assertIn(status, (401, 403), body)
        self.assertEqual(body["error"], "E_ACCESS_DENIED")
        self.assertEqual(self.picker_calls, [], "没有鉴权就不许开原生对话框")


class FolderPickerHelpers(unittest.TestCase):
    def test_pywebview_return_shapes_are_normalised(self):
        self.assertIsNone(first_selected_path(None))
        self.assertIsNone(first_selected_path(""))
        self.assertIsNone(first_selected_path([]))
        self.assertIsNone(first_selected_path(()))
        self.assertEqual(first_selected_path("D:/libs/A"), "D:/libs/A")
        self.assertEqual(first_selected_path(("D:/libs/A",)), "D:/libs/A")
        self.assertEqual(first_selected_path(["D:/libs/A", "D:/libs/B"]), "D:/libs/A")

        class _Wrapped:
            path = "D:/libs/Wrapped"

        self.assertEqual(first_selected_path(_Wrapped()), "D:/libs/Wrapped")

    def test_suggested_name_is_the_folder_basename(self):
        self.assertEqual(suggested_library_name("C:/Papers/MicroBiology"), "MicroBiology")
        self.assertEqual(suggested_library_name("C:/Papers/MicroBiology/"), "MicroBiology")
        self.assertEqual(suggested_library_name(None), "")

    def test_the_dialog_is_created_from_the_window_not_a_new_root(self):
        calls = []

        class _Module:
            FOLDER_DIALOG = object()

        class _Window:
            def create_file_dialog(self, dialog_type, **options):
                calls.append((dialog_type, options))
                return ("D:/libs/Picked",)

        picker = webview_folder_picker(_Window(), _Module())
        self.assertEqual(picker("D:/libs"), "D:/libs/Picked")
        self.assertEqual(calls[0][0], _Module.FOLDER_DIALOG)
        self.assertEqual(calls[0][1]["directory"], "D:/libs")
        self.assertFalse(calls[0][1]["allow_multiple"])

        # 取消：pywebview 返回 None，不能变成空字符串以外的东西。
        self.assertIsNone(webview_folder_picker(
            type("W", (), {"create_file_dialog": lambda self, kind, **kw: None})(),
            _Module())())

    def test_the_slot_starts_on_the_platform_fallback_and_can_be_upgraded(self):
        seen = []
        slot = FolderPickerSlot(fallback=lambda initial: seen.append(initial) or "fallback")
        self.assertEqual(slot.backend, "platform")
        self.assertEqual(slot("D:/x"), "fallback")
        slot.attach(lambda initial: "window")
        self.assertEqual(slot.backend, "window")
        self.assertEqual(slot("D:/x"), "window")
        self.assertEqual(seen, ["D:/x"])


# --------------------------------------------------------------------------- #
# 3. 版本号
# --------------------------------------------------------------------------- #


class VersionBump(unittest.TestCase):
    """「版本只在一处长大」——断言的是这条不变式，不是某个历史字面值。

    Wave 20 写死了 ``3.4.0``，Wave 22 推到 ``3.4.1``、Wave 24 推到 ``3.5.0``、
    Wave 25 推到 ``3.6.0``、Wave 27 推到 ``4.0.0`` 之后，这条断言每发一次版就要
    再绊一次：它守的其实是"三处一致且仍是三段式版本号"，而不是"永远停在某一版"。
    所以这里只守形状与一致性，具体版本号由 ``test_v30_m4_packaging_release``
    那条"包自己报的号"来守。
    """

    def test_package_version_is_a_three_part_major_release(self):
        self.assertRegex(litman.__version__, r"^\d+\.\d+\.\d+$")

    def test_pyproject_matches(self):
        data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(data["project"]["version"], litman.__version__)

    def test_ui_package_json_matches(self):
        data = json.loads((REPO / "ui" / "package.json").read_text(encoding="utf-8"))
        self.assertEqual(data["version"], litman.__version__)


# --------------------------------------------------------------------------- #
# 4. 前端契约
# --------------------------------------------------------------------------- #


class FrontendContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.page = read_page_source(LIBRARY_PAGE)
        cls.api = UI_API.read_text(encoding="utf-8")
        cls.en = UI_EN.read_text(encoding="utf-8")

    def test_the_page_opens_the_native_picker_and_backfills_the_form(self):
        self.assertIn("api.pickFolder(", self.page)
        self.assertIn("FolderSearch", self.page)
        self.assertIn("suggested_name", self.page, "选中文件夹后要回填库名")
        self.assertIn('setRegPath(payload.path)', self.page)
        self.assertIn("/api/system/pick-folder", self.api)

    def test_cancel_does_not_wipe_what_the_user_typed(self):
        # 「取消」是空回答：不能清空路径，也不能把已经写好的库名改掉。
        self.assertIn("if (payload.cancelled || !payload.path) return;", self.page)
        self.assertIn("current.trim() ? current :", self.page)

    def test_the_danger_button_opens_a_confirmation_before_calling_the_api(self):
        self.assertIn("api.removeLibrary(", self.page)
        self.assertIn("setRemoveOpen(true)", self.page)
        self.assertIn("确认取消登记", self.page)
        self.assertIn("/api/libraries/", self.api)
        self.assertIn('"DELETE"', self.api)

    def test_the_dialog_says_out_loud_that_no_file_is_deleted(self):
        for sentence in (
            "仅取消库登记与索引记录",
            "硬盘上的 PDF 与文件夹一个都不会被删除，也不会被移动或改名。",
            "取消登记前会自动创建一份数据库在线备份",
            "确认后这个库会从列表消失，但文件仍在原处，可随时重新登记。",
        ):
            with self.subTest(sentence=sentence):
                self.assertIn(sentence, self.page, "确认弹窗缺少关键说明")

    def test_success_notice_mentions_both_the_backup_and_the_untouched_disk(self):
        self.assertIn("已备份数据库 · 硬盘文件未变动", self.page)
        self.assertIn("硬盘文件未变动", self.page)

    def test_every_new_string_has_an_english_entry(self):
        for key in WAVE20_I18N_KEYS:
            with self.subTest(key=key):
                self.assertIn('"%s":' % key, self.en, "en.ts 缺少词条：%s" % key)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
