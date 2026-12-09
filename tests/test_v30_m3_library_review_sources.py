"""V3.0-M3：文献库 / 待核实与报告 / 数据源与运行配置的离线验收。

守六件事：

1. **登记与浏览**：``POST /api/libraries`` 只接受已存在的目录；``/works`` 的搜索
   覆盖 DOI、标题、作者、年份与文件名，``limit/offset`` 语义正确；
2. **打开 PDF 是越权检查**：必须在库根之内、必须是 ``.pdf``、必须存在；``../``
   与绝对路径一律 403。opener 是注入的，测试绝不真弹阅读器；
3. **ADR-0003 两阶段**：``/plan`` 纯只读（磁盘零变化），``/apply`` 缺确认摘要
   直接 400，审批后执行并清理计划文件与 ``.litman.lock``；
4. **报告导出**：``csv/json/txt/unresolved/doi`` 落盘到 ``reports/``，越界
   ``output_path`` 被拒，导出后锁已释放；
5. **零密钥泄露**：``GET /api/sources`` 只返回环境变量名 + present 布尔，
   哨兵值不得出现在响应原文里；``scihub`` 未经确认即 ``E_SHADOW_RISK_ACK_REQUIRED``；
6. **全部新路由都鉴权**：无 token 一律 401。

全程离线：没有任何下载、没有网络调用、没有真实文件管理器/PDF 阅读器。
"""

import asyncio
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from aiohttp import ClientSession  # noqa: E402

from litman.db import Database  # noqa: E402
from litman.portable import (  # noqa: E402
    PortableConfig,
    init_portable_root,
    load_config,
    save_config,
)

SECRET_SENTINEL = "sk-live-THIS-MUST-NEVER-LEAK-3f9a"


def write_bytes(path: Path, payload: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def sha_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class _Case(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.lib = base / "lib-a"
        self.lib.mkdir()
        self.web = base / "web"
        self.web.mkdir()
        (self.web / "index.html").write_text("<!doctype html><html></html>", encoding="utf-8")
        self.opened: list = []

        from litman.server.app import start_server

        self.handle = await start_server(self.root, self.web, opener=self.opened.append)
        self.base = "http://127.0.0.1:%d" % self.handle.port
        self.token = self.handle.token
        self.session = ClientSession()

    async def asyncTearDown(self) -> None:
        await self.session.close()
        await self.handle.aclose()
        await asyncio.sleep(0.05)
        self._tmp.cleanup()

    # -- helpers -----------------------------------------------------------
    def headers(self, **extra) -> dict:
        merged = {"X-Litman-Token": self.token}
        merged.update(extra)
        return merged

    def lock(self) -> Path:
        return self.root / "data" / ".litman.lock"

    def db(self, fn):
        database = Database(self.root)
        try:
            return fn(database)
        finally:
            database.close()

    async def call(self, method: str, path: str, *, json_body=None, params=None):
        async with self.session.request(method, self.base + path, json=json_body,
                                        params=params, headers=self.headers(),
                                        allow_redirects=False) as response:
            return response.status, await response.json()

    def register(self, library_id: str = "lib-a", name: str = "A") -> None:
        self.db(lambda db: db.register_library(library_id, name, str(self.lib)))

    def add_work_with_file(self, *, doi: str, title: str, rel: str, payload: bytes,
                           family: str = "Zhang", year: int = 2020,
                           primary: bool = True) -> tuple:
        target = write_bytes(self.lib / rel, payload)

        def _run(db):
            work_id = db.upsert_work(doi=doi, kind="ARTICLE", title=title,
                                     first_author_family=family, year=year,
                                     bib={"authors": [family], "journal": "J. Test",
                                          "year": year})
            file_id = db.upsert_file(library_id="lib-a", rel_path=rel,
                                     size_bytes=len(payload), sha256=sha_of(target),
                                     mtime_ns=target.stat().st_mtime_ns)
            db.link_work_file(work_id, file_id, "lib-a", is_primary=primary)
            return work_id, file_id

        return self.db(_run)


class LibraryTests(_Case):
    async def test_register_library_and_reject_bad_paths(self):
        status, body = await self.call("POST", "/api/libraries",
                                       json_body={"name": "Test Lib", "path": str(self.lib)})
        self.assertEqual(status, 201, body)
        self.assertEqual(body["library"]["id"], "test-lib")
        self.assertFalse(self.lock().exists())

        status, body = await self.call("POST", "/api/libraries",
                                       json_body={"name": "Test Lib", "path": str(self.lib)})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "E_LIBRARY_DUPLICATE")

        status, body = await self.call("POST", "/api/libraries",
                                       json_body={"name": "X", "path": str(self.lib / "nope")})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_LIBRARY_PATH")

        status, body = await self.call("POST", "/api/libraries", json_body={"name": "X"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_LIBRARY_ARG")
        self.assertFalse(self.lock().exists())

    async def test_works_search_and_paging(self):
        self.register()
        self.add_work_with_file(doi="10.1/alpha", title="Deep Learning", rel="A/alpha.pdf",
                                payload=b"%PDF-1.4 alpha", family="Zhang", year=2020)
        self.add_work_with_file(doi="10.1/beta", title="Protein Folding", rel="B/beta.pdf",
                                payload=b"%PDF-1.4 beta", family="Curie", year=1999)

        status, body = await self.call("GET", "/api/libraries/lib-a/works")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["total"], 2)
        self.assertEqual(body["counts"], {"works": 2, "files": 2, "missing": 0})
        titles = [item["title"] for item in body["items"]]
        self.assertEqual(titles, ["Protein Folding", "Deep Learning"])  # Curie < Zhang
        first = body["items"][0]
        self.assertEqual(first["files"][0]["rel_path"], "B/beta.pdf")
        self.assertTrue(first["files"][0]["exists"])
        self.assertEqual(first["files"][0]["size_bytes"], len(b"%PDF-1.4 beta"))

        for needle, expected in (("alpha", 1), ("10.1/BETA", 1), ("zhang", 1),
                                 ("2020", 1), ("beta.pdf", 1), ("nothing", 0)):
            status, body = await self.call("GET", "/api/libraries/lib-a/works",
                                           params={"q": needle})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["total"], expected, needle)

        status, body = await self.call("GET", "/api/libraries/lib-a/works",
                                       params={"limit": 1, "offset": 1})
        self.assertEqual(body["total"], 2)
        self.assertEqual([item["title"] for item in body["items"]], ["Deep Learning"])

        status, body = await self.call("GET", "/api/libraries/lib-a/works",
                                       params={"state": "bogus"})
        self.assertEqual(status, 400)
        self.assertFalse(self.lock().exists())

    async def test_missing_file_is_reported_not_hidden(self):
        self.register()
        work_id = self.add_work_with_file(doi="10.1/gone", title="Gone", rel="g/gone.pdf",
                                          payload=b"%PDF-1.4 gone")[0]
        (self.lib / "g/gone.pdf").unlink()
        status, body = await self.call("GET", "/api/libraries/lib-a/works")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["counts"]["missing"], 1)
        self.assertFalse(body["items"][0]["files"][0]["exists"])
        self.assertEqual(body["items"][0]["work_id"], work_id)

    async def test_unknown_library_is_404(self):
        status, body = await self.call("GET", "/api/libraries/nope/works")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "E_LIBRARY_MISSING")

    async def test_open_file_ok_and_authorisation(self):
        self.register()
        self.add_work_with_file(doi="10.1/open", title="Open", rel="A/open.pdf",
                                payload=b"%PDF-1.4 open")
        write_bytes(self.lib / "A" / "note.txt", b"not a pdf")
        write_bytes(self.root / "outside.pdf", b"%PDF-1.4 outside")

        status, body = await self.call("POST", "/api/libraries/lib-a/open-file",
                                       json_body={"rel_path": "A/open.pdf"})
        self.assertEqual(status, 200, body)
        self.assertEqual(len(self.opened), 1)
        self.assertTrue(self.opened[0].endswith("open.pdf"))
        self.assertFalse(self.lock().exists())

        for rel, code in (("../outside.pdf", 403), ("A/../../outside.pdf", 403),
                          (str(self.root / "outside.pdf"), 403),
                          ("A/note.txt", 400), ("A/missing.pdf", 404)):
            status, body = await self.call("POST", "/api/libraries/lib-a/open-file",
                                           json_body={"rel_path": rel})
            self.assertEqual(status, code, (rel, body))
        self.assertEqual(len(self.opened), 1, "a rejected path must never reach the opener")

    async def test_open_file_needs_rel_path(self):
        self.register()
        status, body = await self.call("POST", "/api/libraries/lib-a/open-file", json_body={})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_PATH_REQUIRED")


class PlanTests(_Case):
    async def test_plan_is_read_only_and_apply_needs_summary(self):
        self.register()
        payload = b"%PDF-1.4 duplicate"
        self.add_work_with_file(doi="10.1/dup", title="Dup", rel="A/dup.pdf", payload=payload)
        self.add_work_with_file(doi="10.1/dup", title="Dup", rel="A/dup-copy.pdf",
                                payload=payload, primary=False)

        status, body = await self.call("POST", "/api/libraries/lib-a/plan",
                                       json_body={"kind": "boom"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_PLAN_KIND")

        status, plan = await self.call("POST", "/api/libraries/lib-a/plan",
                                       json_body={"kind": "dedup"})
        self.assertEqual(status, 200, plan)
        self.assertEqual(plan["summary"]["by_type"]["DELETE"], 1)
        self.assertTrue(Path(plan["plan_path"]).is_file())
        self.assertTrue((self.lib / "A/dup-copy.pdf").is_file(), "planning must not delete")
        self.assertFalse(self.lock().exists())

        status, body = await self.call("POST", "/api/libraries/lib-a/apply",
                                       json_body={"plan_sha256": plan["plan_sha256"],
                                                  "confirm_summary": "   "})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_APPROVAL_REQUIRED")
        self.assertTrue((self.lib / "A/dup-copy.pdf").is_file())

        status, body = await self.call("POST", "/api/libraries/lib-a/apply",
                                       json_body={"plan_sha256": "0" * 64,
                                                  "confirm_summary": "ok"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_PLAN_MISSING")

    async def test_apply_dedup_after_approval_cleans_up(self):
        self.register()
        payload = b"%PDF-1.4 duplicate"
        self.add_work_with_file(doi="10.1/dup", title="Dup", rel="A/dup.pdf", payload=payload)
        self.add_work_with_file(doi="10.1/dup", title="Dup", rel="A/dup-copy.pdf",
                                payload=payload, primary=False)
        _, plan = await self.call("POST", "/api/libraries/lib-a/plan",
                                  json_body={"kind": "dedup"})

        status, body = await self.call("POST", "/api/libraries/lib-a/apply",
                                       json_body={"plan_sha256": plan["plan_sha256"],
                                                  "confirm_summary": "去重：删除 1 份重复副本"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["count"], 1)
        self.assertTrue(body["approval_id"])
        self.assertFalse((self.lib / "A/dup-copy.pdf").exists())
        self.assertTrue((self.lib / "A/dup.pdf").is_file())
        self.assertFalse(Path(plan["plan_path"]).exists(), "plan file is single-use")
        self.assertFalse(self.lock().exists(), "the lock must be released before the response")

        def _approvals(db):
            return db._conn.execute(
                "SELECT COUNT(*) AS n FROM approvals WHERE consumed_at IS NOT NULL").fetchone()["n"]

        self.assertEqual(self.db(_approvals), 1)

        status, body = await self.call("POST", "/api/libraries/lib-a/apply",
                                       json_body={"plan_sha256": plan["plan_sha256"],
                                                  "confirm_summary": "again"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_PLAN_MISSING")

    async def test_organize_plan_moves_only_after_approval(self):
        self.register()
        self.add_work_with_file(doi="10.1/org", title="A Study", rel="loose.pdf",
                                payload=b"%PDF-1.4 loose", family="Zhang", year=2021)

        status, plan = await self.call("POST", "/api/libraries/lib-a/plan",
                                       json_body={"kind": "organize", "recursive": False})
        self.assertEqual(status, 200, plan)
        self.assertEqual(plan["summary"]["by_type"]["MOVE"], 1)
        action = plan["actions"][0]
        self.assertTrue(action["target_path"].replace("\\", "/").endswith(
            "Zh/Zhang - 2021 - A Study.pdf"))
        self.assertTrue((self.lib / "loose.pdf").is_file(), "organize planning is read-only")
        self.assertFalse(Path(action["target_path"]).exists())

        status, body = await self.call("POST", "/api/libraries/lib-a/apply",
                                       json_body={"plan_sha256": plan["plan_sha256"],
                                                  "confirm_summary": "整理：按作者分类归档 1 份"})
        self.assertEqual(status, 200, body)
        self.assertFalse((self.lib / "loose.pdf").exists())
        self.assertTrue(Path(action["target_path"]).is_file())
        self.assertFalse(self.lock().exists())

        status, body = await self.call("GET", "/api/libraries/lib-a/works")
        self.assertEqual(body["items"][0]["files"][0]["rel_path"],
                         "Zh/Zhang - 2021 - A Study.pdf")


class ReviewReportTests(_Case):
    def seed_job(self) -> int:
        self.register()
        self.add_work_with_file(doi="10.1/ok", title="Verified Paper", rel="A/ok.pdf",
                                payload=b"%PDF-1.4 ok")
        self.add_work_with_file(doi="10.1/bad", title="Broken Paper", rel="A/bad.pdf",
                                payload=b"%PDF-1.4 bad")
        self.add_work_with_file(doi="10.1/wait", title="Waiting Paper", rel="A/wait.pdf",
                                payload=b"%PDF-1.4 wait")

        def _run(db):
            job_id = db.create_job("lib-a", "pipeline")
            ok = db.add_job_item(job_id, "10.1/ok", source="openalex")
            bad = db.add_job_item(job_id, "10.1/bad", source="europepmc")
            wait = db.add_job_item(job_id, "10.1/wait", source="openalex")
            db.update_item_stage(ok, "SUCCESS", state="SUCCESS", verified=True)
            db.update_item_stage(bad, "NEED_REVIEW", state="DOWNLOADED",
                                 error_code="E_NEED_REVIEW")
            db.update_item_stage(wait, "NEED_APPROVAL", state="DOWNLOADED",
                                 error_code="E_EXISTING_DAMAGED")
            db.update_job_state(job_id, "DONE", stage="COMPLETED")

            work = db.get_work_by_doi("10.1/ok")
            sha = db._conn.execute(
                "SELECT sha256 FROM files WHERE rel_path = 'A/ok.pdf'").fetchone()["sha256"]
            db.put_validation_cache(sha256=sha, validator_version="test-1", status="OK",
                                    page_count=12, has_text_layer=True, is_image_scan=False,
                                    anomalies=[], metadata={"title": "Verified Paper"},
                                    text_sample="Verified Paper body")
            db.record_identity_evidence(work["id"], "MATCHED_BY_DOI",
                                        {"fields": {"title_similarity": 0.97,
                                                    "author_family_found": True,
                                                    "year_found": True}})
            return job_id

        return self.db(_run)

    async def test_jobs_list_and_review_items(self):
        job_id = self.seed_job()
        status, body = await self.call("GET", "/api/jobs")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["jobs"][0]["id"], job_id)
        self.assertEqual(body["jobs"][0]["total"], 3)
        self.assertEqual(body["jobs"][0]["by_state"],
                         {"SUCCESS": 1, "DOWNLOADED": 2})
        self.assertFalse(self.lock().exists())

        status, body = await self.call("GET", "/api/review/items",
                                       params={"job_id": "latest"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["job_id"], job_id)
        self.assertEqual(body["counts"]["total"], 3)
        self.assertEqual(body["counts"]["by_stage"]["NEED_REVIEW"], 1)
        by_doi = {item["doi"]: item for item in body["items"]}
        self.assertEqual(by_doi["10.1/ok"]["archived_rel_path"], "A/ok.pdf")
        self.assertEqual(by_doi["10.1/ok"]["validation"]["tech"]["page_count"], 12)
        self.assertEqual(by_doi["10.1/ok"]["validation"]["identity"]["method"],
                         "MATCHED_BY_DOI")
        self.assertEqual(
            by_doi["10.1/ok"]["validation"]["identity"]["title_similarity"], 0.97)
        self.assertIsNone(by_doi["10.1/bad"]["validation"], "no evidence yet → null, not noise")

        status, body = await self.call("GET", "/api/review/items", params={"state": "FAILED"})
        self.assertEqual(status, 200)
        self.assertEqual(body["counts"]["shown"], 0)

        status, body = await self.call("GET", "/api/review/items",
                                       params={"state": "NEED_APPROVAL"})
        self.assertEqual([item["doi"] for item in body["items"]], ["10.1/wait"])

        status, body = await self.call("GET", "/api/review/items",
                                       params={"state": "attention"})
        self.assertEqual(sorted(item["doi"] for item in body["items"]),
                         ["10.1/bad", "10.1/wait"])

        status, body = await self.call("GET", "/api/review/items", params={"state": "BAD"})
        self.assertEqual(status, 400)
        self.assertFalse(self.lock().exists())

    async def test_review_items_without_jobs_is_404(self):
        status, body = await self.call("GET", "/api/review/items")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "E_JOB_MISSING")

    async def test_report_export_all_formats(self):
        job_id = self.seed_job()
        for fmt, suffix in (("csv", ".csv"), ("json", ".json"), ("txt", ".txt"),
                            ("unresolved", ".json")):
            status, body = await self.call("POST", "/api/reports/export",
                                           json_body={"format": fmt, "job_id": job_id})
            self.assertEqual(status, 200, body)
            path = Path(body["path"])
            self.assertTrue(path.is_file(), fmt)
            self.assertTrue(path.name.endswith(suffix), path.name)
            self.assertEqual(body["job_id"], job_id)
            self.assertFalse(self.lock().exists(), fmt)
        csv_text = next((self.root / "reports").glob("job-%d-csv.csv" % job_id)).read_text(
            encoding="utf-8")
        self.assertIn("10.1/ok", csv_text)

        status, body = await self.call("POST", "/api/reports/export",
                                       json_body={"format": "unresolved", "job_id": "latest"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["unresolved_count"], 2)
        self.assertEqual(body["total_items"], 3)

        status, body = await self.call("POST", "/api/reports/export",
                                       json_body={"format": "doi", "job_id": job_id})
        self.assertEqual(status, 200, body)
        lists = body["lists"]
        self.assertEqual(lists["success_dois.txt"]["count"], 1)
        self.assertTrue(Path(lists["review_dois.txt"]["path"]).is_file())

        status, body = await self.call("POST", "/api/reports/export",
                                       json_body={"format": "xml"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_REPORT_FORMAT")

        status, body = await self.call("POST", "/api/reports/export",
                                       json_body={"format": "csv", "job_id": job_id,
                                                  "output_path": str(self._tmp.name + "/../x.csv")})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_OUTPUT_PATH")

        status, body = await self.call("POST", "/api/reports/export",
                                       json_body={"format": "csv", "job_id": 99999})
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "E_JOB_MISSING")

    async def test_open_reports_dir_uses_injected_opener(self):
        status, body = await self.call("POST", "/api/reports/open-dir", json_body={})
        self.assertEqual(status, 200, body)
        self.assertTrue((self.root / "reports").is_dir())
        self.assertEqual(self.opened[-1], str(self.root / "reports"))


class SourceSettingsTests(_Case):
    async def test_sources_never_leak_secret_values(self):
        import os

        os.environ["WILEY_TDM_TOKEN"] = SECRET_SENTINEL
        self.addCleanup(os.environ.pop, "WILEY_TDM_TOKEN", None)
        os.environ.pop("OPENALEX_API_KEY", None)

        async with self.session.get(self.base + "/api/sources", headers=self.headers()) as resp:
            self.assertEqual(resp.status, 200)
            raw = await resp.text()
            payload = json.loads(raw)
        self.assertNotIn(SECRET_SENTINEL, raw, "an environment value escaped the API")
        self.assertTrue(payload["ok"])
        self.assertIn("scihub", payload["last_resort"])

        by_name = {item["name"]: item for item in payload["sources"]}
        self.assertTrue(by_name["scihub"]["last_resort"])
        self.assertFalse(by_name["scihub"]["enabled"])
        wiley = by_name["wiley_tdm"]
        env = {entry["name"]: entry["present"] for entry in wiley["env"]}
        self.assertIs(env["WILEY_TDM_TOKEN"], True)
        self.assertIn("WILEY_TDM_CLIENT_TOKEN", env)
        self.assertNotIn(SECRET_SENTINEL, json.dumps(env))
        openalex = {entry["name"]: entry["present"] for entry in by_name["openalex"]["env"]}
        self.assertIs(openalex["OPENALEX_API_KEY"], False)

        runtime = payload["runtime"]
        self.assertEqual(runtime["workflow_mode"], "two-stage")
        self.assertEqual(runtime["prefetch_concurrency"], 4)
        self.assertIn("temp_max_bytes", runtime)
        self.assertFalse(self.lock().exists())

    async def test_toggle_source_and_policy_lock(self):
        status, body = await self.call("POST", "/api/sources/toggle",
                                       json_body={"name": "openalex", "enabled": False})
        self.assertEqual(status, 200, body)
        self.assertFalse(body["source"]["enabled"])
        self.assertIn("openalex", load_config(self.paths).disabled_sources)

        status, body = await self.call("GET", "/api/sources")
        openalex = next(item for item in body["sources"] if item["name"] == "openalex")
        self.assertFalse(openalex["enabled"])

        status, body = await self.call("POST", "/api/sources/toggle",
                                       json_body={"name": "openalex", "enabled": True})
        self.assertEqual(status, 200)
        self.assertNotIn("openalex", load_config(self.paths).disabled_sources)

        status, body = await self.call("POST", "/api/sources/toggle",
                                       json_body={"name": "scihub", "enabled": True})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_SHADOW_RISK_ACK_REQUIRED")
        self.assertIn("未经版权许可", body["risk_notice"])
        self.assertFalse(load_config(self.paths).enable_shadow_library_fallback)

        # 带上确认才允许登记；登记后仍永不抓取。
        status, body = await self.call("POST", "/api/sources/toggle",
                                       json_body={"name": "scihub", "enabled": True,
                                                  "acknowledge_risk": True})
        self.assertEqual(status, 200, body)
        self.assertTrue(load_config(self.paths).enable_shadow_library_fallback)
        self.assertIn("未经版权许可", body["source"]["risk_notice"])

        status, body = await self.call("POST", "/api/sources/toggle",
                                       json_body={"name": "not-a-source", "enabled": True})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_SOURCE_UNKNOWN")

        status, body = await self.call("POST", "/api/sources/toggle",
                                       json_body={"name": "openalex", "enabled": "yes"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_SOURCE_FLAG")

    async def test_runtime_patch_whitelist_and_secret_rejection(self):
        status, body = await self.call("PATCH", "/api/settings/runtime",
                                       json_body={"workflow_mode": "unattended",
                                                  "prefetch_concurrency": 6,
                                                  "proxy_url": "http://127.0.0.1:7890"})
        self.assertEqual(status, 200, body)
        self.assertEqual(body["runtime"]["workflow_mode"], "unattended")
        saved = load_config(self.paths)
        self.assertEqual(saved.workflow_mode, "unattended")
        self.assertEqual(saved.prefetch_concurrency, 6)
        self.assertEqual(saved.proxy_url, "http://127.0.0.1:7890")

        status, body = await self.call("PATCH", "/api/settings/runtime",
                                       json_body={"api_key": "sk-should-be-refused"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_SECRET_FIELD")

        status, body = await self.call("PATCH", "/api/settings/runtime",
                                       json_body={"nested": {"secret_token": "x"}})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_SECRET_FIELD")

        settings_text = self.paths.settings.read_text(encoding="utf-8")
        self.assertNotIn("sk-should-be-refused", settings_text)

        status, body = await self.call("PATCH", "/api/settings/runtime",
                                       json_body={"temp_max_bytes": 1})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_UNKNOWN_FIELD")

        status, body = await self.call("PATCH", "/api/settings/runtime",
                                       json_body={"prefetch_concurrency": 99})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_CONFIG_PREFETCH_CONCURRENCY")

        status, body = await self.call("PATCH", "/api/settings/runtime",
                                       json_body={"proxy_url": "http://user:pass@127.0.0.1:1"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "E_CONFIG_PROXY_SECRET")
        self.assertFalse(self.lock().exists())


class AuthTests(_Case):
    async def test_every_m3_route_requires_token(self):
        routes = [
            ("POST", "/api/libraries"),
            ("GET", "/api/libraries/lib-a/works"),
            ("POST", "/api/libraries/lib-a/open-file"),
            ("POST", "/api/libraries/lib-a/plan"),
            ("POST", "/api/libraries/lib-a/apply"),
            ("GET", "/api/jobs"),
            ("GET", "/api/review/items"),
            ("POST", "/api/reports/export"),
            ("POST", "/api/reports/open-dir"),
            ("GET", "/api/sources"),
            ("POST", "/api/sources/toggle"),
            ("PATCH", "/api/settings/runtime"),
        ]
        for method, path in routes:
            async with self.session.request(method, self.base + path, json={}) as response:
                self.assertEqual(response.status, 401, "%s %s" % (method, path))
                body = await response.json()
                self.assertEqual(body["error"], "E_ACCESS_DENIED")
            async with self.session.request(method, self.base + path, json={},
                                            headers={"X-Litman-Token": "wrong"}) as response:
                self.assertEqual(response.status, 401, "%s %s" % (method, path))
        self.assertFalse(self.lock().exists())


if __name__ == "__main__":
    unittest.main()
