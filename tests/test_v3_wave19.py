"""V3.3 Wave 19：审批执行页右键管理 + Phase B 的 OpenAlex 429 熔断与免费源接力。

四组断言，各守一条底线：

1. **弹窗里的右键菜单只能看，不能改**（ADR-0003）：``PlanInspector`` 的「需人工
   处理」与「动作明细」两页都接同一套 ``useContextMenu`` / ``<ContextMenu>``，
   但菜单里只有"打开 / 定位 / 复制"三类项——没有一个能改名、移动或删除文件。
   ``Escape`` 在菜单打开时只关菜单，绝不把整张审批单一起关掉（勾选不能这样丢）。
2. **额度墙不是故障**：OpenAlex 回 ``429``/``402``/``403`` 时立刻熔断，本轮不再
   请求它；剩余的 DOI 一律由 Crossref → Europe PMC → DataCite 接力补全，并且
   全部经过 ``metadata_guard`` 的同一道闸门。一次偶发 ``429`` 后紧跟 ``200``
   不算墙（那是重试的意义）。
3. **凭证只去一处**：``OPENALEX_API_KEY`` 只出现在发往 ``api.openalex.org`` 的
   URL 里；Crossref / Europe PMC / DataCite 的 URL 里连 ``api_key`` 这个词都不许
   出现，Crossref 只带 ``mailto`` 进 Polite Pool。
4. **旧契约一条都不能破**：OpenAlex 自己用 ``200`` 回答了这一批时，它对未命中
   DOI 的 ``not_found`` 语义不被回退源覆盖；只有 OpenAlex 失败（或已熔断）且所有
   回退源也都瞬态失败，才记 ``transient_errors`` 并保持 pending。

全程离线：假 client 记录每一条 URL，没有真实网络、没有临时文件残留。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)
from tests.ui_source import read_page_source  # noqa: E402

from litman.adoption import (  # noqa: E402
    QuotaState,
    enrich_doi_bibliography,
    resolve_missing_dois,
    run_adoption,
)
from litman.adoption.enrich import (  # noqa: E402
    CROSSREF_WORKS,
    DATACITE_DOIS,
    EUROPEPMC_SEARCH,
    OPENALEX_WORKS,
    ProviderBreaker,
)
from litman.db import Database  # noqa: E402
from litman.portable import PortableConfig, init_portable_root, save_config  # noqa: E402

UI = REPO / "ui" / "src"

#: 与 Wave 17/18 同一条规矩：个人路径一律片段拼接，连单个关键词都拼不出来。
LEAK_PATTERNS = (
    "C:" + "\\" + "Users" + "\\" + "Me" + "teor",
    "C:/" + "Users" + "/" + "Me" + "teor",
    "E:" + "\\" + "Soft" + "wares",
    "F:" + "\\" + "Papers" + "Back",
    "D:" + "\\" + "Apps" + "\\" + "Zot" + "ero",
    "__" + "Matters" + "__",
)


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #


class _Portable:
    """一个最小可用的 portable root + library + DB，不需要 PDF 也能跑 B 阶段。"""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.root = base / "portable"
        self.root.mkdir(parents=True, exist_ok=True)
        self.paths = init_portable_root(self.root)
        save_config(self.paths, PortableConfig())
        self.library = base / "library"
        self.library.mkdir(parents=True, exist_ok=True)
        self.db = Database(self.root)
        self.db.register_library("main", "Main", str(self.library))

    def work(self, *, doi, title, rel, family="Smith", year=2020) -> int:
        """一份"已入库但书目不全"的作品：``bib_json`` 只有阶段 A 的痕迹。"""
        path = self.library / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4 fake\n")
        stat = path.stat()
        work_id = self.db.upsert_work(doi=doi, title=title, first_author_family=family,
                                      year=year, bib={"adopt_method": "adopt_pdf_doi"})
        file_id = self.db.upsert_file(
            library_id="main", rel_path=rel, size_bytes=stat.st_size,
            sha256="0" * 64, mtime_ns=stat.st_mtime_ns,
            tech_state="VERIFIED", validator_version="test")
        self.db.link_work_file(work_id, file_id, "main", is_primary=True)
        return work_id

    def close(self) -> None:
        self.db.close()


class _Client:
    """``client.get(url) -> (status, payload)``，并把每条 URL 都记下来。"""

    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[str] = []

    def get(self, url: str) -> tuple:
        self.calls.append(url)
        return self.handler(url)

    def hits(self, needle: str) -> list[str]:
        return [url for url in self.calls if needle in url]


def _openalex_payload(doi: str, title: str, year: int = 2020, family: str = "Jane Smith"):
    return {"results": [{
        "doi": "https://doi.org/%s" % doi,
        "title": title,
        "publication_year": year,
        "type": "article",
        "primary_location": {"source": {"display_name": "Journal of Relays"}},
        "biblio": {"volume": "7", "first_page": "11", "last_page": "19"},
        "authorships": [{"author": {"display_name": family}}],
    }]}


def _crossref_payload(items: list):
    return {"message": {"items": items}}


def _crossref_item(doi: str, title: str, year: int = 2020, family: str = "Smith"):
    return {"DOI": doi, "title": [title],
            "container-title": ["Crossref Journal"],
            "volume": "12", "page": "101-110",
            "issued": {"date-parts": [[year]]},
            "author": [{"family": family, "given": "Jane"}]}


def _europepmc_payload(items: list):
    return {"hitCount": len(items), "resultList": {"result": items}}


def _europepmc_item(doi: str, title: str, year: int = 2020, family: str = "Smith"):
    return {"doi": doi, "title": title, "pubYear": str(year),
            "pubType": "research-article",
            "journalInfo": {"journal": {"title": "Europe PMC Journal"}, "volume": "3"},
            "pageInfo": "e1000",
            "authorList": {"author": [{"fullName": "%s J" % family,
                                       "lastName": family, "initials": "J"}]},
            "abstractText": "<p>An abstract that arrives wrapped in markup.</p>"}


def _datacite_payload(doi: str, title: str, year: int = 2020, family: str = "Smith"):
    return {"data": {"id": doi, "attributes": {
        "doi": doi,
        "titles": [{"title": title}],
        "publicationYear": year,
        "publisher": "Zenodo",
        "types": {"resourceTypeGeneral": "Preprint"},
        "creators": [{"name": "%s, Jane" % family, "familyName": family,
                      "givenName": "Jane"}],
        "descriptions": [{"descriptionType": "Abstract",
                          "description": "Deposited abstract."}],
    }}}


def _host_of(url: str) -> str:
    lowered = url.lower()
    if "api.openalex.org" in lowered:
        return "openalex"
    if "api.crossref.org" in lowered:
        return "crossref"
    if "europepmc" in lowered:
        return "europepmc"
    if "api.datacite.org" in lowered:
        return "datacite"
    return "unknown"


# --------------------------------------------------------------------------- #
# 1. 熔断器本身
# --------------------------------------------------------------------------- #


class QuotaStateTests(unittest.TestCase):
    def test_the_breaker_is_one_way_and_reports_four_sources(self):
        state = QuotaState()
        self.assertFalse(state.exhausted)
        state.note("crossref", 3)
        state.trip("http_429")
        state.trip("http_402")
        self.assertTrue(state.exhausted)
        self.assertEqual(state.openalex_reason, "http_429", "第一次记录的原因不许被覆盖")
        self.assertEqual(sorted(state.sources_used()), sorted(
            ["openalex", "crossref", "europepmc", "datacite"]))
        self.assertEqual(state.sources_used()["crossref"], 3)
        self.assertEqual(state.sources_used()["openalex"], 0)
        self.assertIs(ProviderBreaker, QuotaState, "两个名字必须指向同一个熔断器")
        payload = state.snapshot()
        self.assertTrue(payload["openalex_tripped"])
        json.dumps(payload)


# --------------------------------------------------------------------------- #
# 2. B1 —— 429 熔断 + 50-DOI 批量接力
# --------------------------------------------------------------------------- #


class B1QuotaTripsToCrossrefTests(unittest.TestCase):
    """51 篇已有 DOI：第一次 OpenAlex 就撞墙，后面再也不能打它。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pack = _Portable(Path(self._tmp.name))
        self.addCleanup(self.pack.close)
        self.dois = ["10.5555/work.%02d" % index for index in range(51)]
        for index, doi in enumerate(self.dois):
            self.pack.work(doi=doi, title="Work %02d" % index, rel="w-%02d.pdf" % index)

    def test_one_429_trips_the_breaker_and_crossref_finishes_the_job(self):
        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 429, {"error": "Daily rate limit exceeded"}
            if host == "crossref":
                found = [doi for doi in self.dois if "doi:" + doi in url]
                return 200, _crossref_payload(
                    [_crossref_item(doi, "Work of %s" % doi) for doi in found])
            return 200, {"message": {"items": []}}

        client = _Client(handler)
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0)

        self.assertEqual(len(client.hits("api.openalex.org")), 1,
                         "熔断之后不许再为第二批重试 OpenAlex")
        self.assertEqual(result["enriched"], 51)
        self.assertEqual(result["transient_errors"], 0, "有源回答了，就不是瞬态失败")
        self.assertTrue(result["openalex_quota_exhausted"])
        self.assertEqual(result["openalex_quota_reason"], "http_429")
        self.assertEqual(result["sources_used"]["crossref"], 51)
        self.assertEqual(result["sources_used"]["openalex"], 0)

        rows = self.pack.db._conn.execute(
            "SELECT bib_json FROM works ORDER BY id").fetchall()
        bibs = [json.loads(row["bib_json"]) for row in rows]
        self.assertTrue(all(bib.get("adopt_bib_enriched") is True for bib in bibs))
        self.assertTrue(all(bib.get("journal") == "Crossref Journal" for bib in bibs))
        self.assertTrue(all(bib.get("pages") == "101-110" for bib in bibs))

    def test_the_crossref_relay_still_batches_fifty_dois_per_request(self):
        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 429, {}
            return 200, _crossref_payload([])

        client = _Client(handler)
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0)
        crossref_calls = client.hits(CROSSREF_WORKS)
        self.assertEqual(len(crossref_calls), 2)
        self.assertEqual(crossref_calls[0].count("doi%3A10.5555") +
                         crossref_calls[0].count("doi:10.5555"), 50)
        self.assertIn("rows=50", crossref_calls[0])
        # Crossref 真实回答了 200（只是没命中），所以这一批是"确认未收录"，
        # 不是瞬态失败——旧契约的 not_found 语义必须原样保留。
        self.assertEqual(result["not_found"], 51)
        self.assertEqual(result["transient_errors"], 0)
        self.assertFalse(result["openalex_quota_exhausted"] is None)

    def test_a_single_429_followed_by_two_hundred_is_not_a_wall(self):
        state = _Client(lambda url: (429, {}) if "api.openalex.org" in url else (200, {}))
        replies = iter([(429, {}), (200, _openalex_payload(self.dois[0], "Work 00"))])

        def flaky(url: str):
            if "api.openalex.org" not in url:
                return 200, {"message": {"items": []}}
            return next(replies, (200, {"results": []}))

        client = _Client(flaky)
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0, limit=1)
        self.assertFalse(result["openalex_quota_exhausted"],
                         "一次 429 后重试成功，说明那只是抖动，不是额度墙")
        self.assertEqual(result["enriched"], 1)
        self.assertEqual(state.calls, [])


    def test_a_bare_429_is_retried_once_and_then_trips(self):
        """没有 daily/credit 提示的 429 只给一次机会，第二次就认定是墙。"""
        self.pack.work(doi="10.5555/lonely", title="Only work", rel="only.pdf")

        def handler(url: str):
            if "api.openalex.org" in url:
                return 429, {}  # 不含任何额度提示
            return 200, {"message": {"items": []}}

        client = _Client(handler)
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0)
        self.assertEqual(len(client.hits("api.openalex.org")), 2,
                         "一次 429 不判墙，重试一次仍 429 才熔断")
        self.assertTrue(result["openalex_quota_exhausted"])

    def test_payment_and_forbidden_also_trip_on_the_first_answer(self):
        self.pack.work(doi="10.5555/paid", title="Paid tier only", rel="paid.pdf")
        for status in (402, 403):
            with self.subTest(status=status):
                breaker = QuotaState()
                client = _Client(lambda url: (status, {"error": "upgrade required"}))
                enrich_doi_bibliography(self.pack.db, "main", client=client,
                                        polite_delay=0, quota=breaker)
                self.assertTrue(breaker.openalex_tripped)
                self.assertEqual(breaker.openalex_reason, "http_%d" % status)
                self.assertEqual(len(client.hits("api.openalex.org")), 1,
                                 "402/403 是结论，不该重试")

    def test_the_breaker_short_circuits_before_any_request(self):
        breaker = QuotaState(openalex_tripped=True)
        client = _Client(lambda url: (200, _openalex_payload(self.dois[0], "Work 00")))
        enrich_doi_bibliography(self.pack.db, "main", client=client,
                                polite_delay=0, limit=1, quota=breaker)
        self.assertEqual(client.hits("api.openalex.org"), [],
                         "熔断之后连第一次请求都不该发出")
        self.assertNotEqual(client.calls, [], "但免费源必须被问到")


# --------------------------------------------------------------------------- #
# 3. B1 —— 部分命中后的三级接力（Crossref → Europe PMC → DataCite）
# --------------------------------------------------------------------------- #


class B1RelayChainTests(unittest.TestCase):
    """OpenAlex 命中 1/3，剩下的两个必须由免费源补上，且都要过同一道闸门。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pack = _Portable(Path(self._tmp.name))
        self.addCleanup(self.pack.close)
        self.dois = ["10.5555/alpha", "10.5555/beta", "10.5555/gamma"]
        for doi in self.dois:
            self.pack.work(doi=doi, title="Title of %s" % doi, rel="%s.pdf" % doi[-5:])
        # 第四篇故意做成"文件名与远端记录毫无关系"，用来证明接力结果同样过闸门。
        self.pack.work(doi="10.5555/delta",
                       title="SVScore a novel method for scoring structural variants",
                       rel="Zh/Ganel - 2017 - SVScore a novel method for scoring structural variants.pdf",
                       family="Ganel", year=2017)

    def _client(self):
        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 200, _openalex_payload("10.5555/alpha", "Title of alpha", 2020)
            if host == "crossref":
                return 200, _crossref_payload([])  # 真实回答，但这一批一条都没有
            if host == "europepmc":
                if "beta" in url:
                    return 200, _europepmc_payload([
                        _europepmc_item("10.5555/beta", "Title of beta", 2020)])
                return 200, _europepmc_payload([])
            if host == "datacite":
                if "gamma" in url:
                    return 200, _datacite_payload("10.5555/gamma", "Title of gamma", 2020)
                if "delta" in url:
                    # 预印本仓库里的另一篇论文：标题、作者都与文件名冲突。
                    return 200, _datacite_payload(
                        "10.5555/delta",
                        "OPAL a machine learning approach to predicting protein function",
                        2018, family="Sharma")
                return 200, {"data": {}}
            return 404, {}

        return _Client(handler)

    def test_crossref_then_europepmc_then_datacite_each_fill_their_own_dois(self):
        client = self._client()
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0)

        self.assertEqual(result["enriched"], 3, "alpha/beta/gamma 都要补齐")
        self.assertEqual(result["sources_used"]["openalex"], 1)
        self.assertEqual(result["sources_used"]["europepmc"], 1)
        # gamma 补上了、delta 被闸门拒绝，两条都算 DataCite 的命中（命中≠采信）。
        self.assertEqual(result["sources_used"]["datacite"], 2)
        self.assertEqual(result["sources_used"]["crossref"], 0)
        self.assertFalse(result["openalex_quota_exhausted"])

        by_doi = {row["doi"]: json.loads(row["bib_json"]) for row in
                  self.pack.db._conn.execute("SELECT doi, bib_json FROM works")}
        self.assertEqual(by_doi["10.5555/alpha"]["journal"], "Journal of Relays")
        self.assertEqual(by_doi["10.5555/beta"]["journal"], "Europe PMC Journal")
        self.assertEqual(by_doi["10.5555/beta"]["volume"], "3")
        self.assertEqual(by_doi["10.5555/gamma"]["journal"], "Zenodo")
        self.assertIn("Deposited abstract", by_doi["10.5555/gamma"]["abstract"])

    def test_a_relay_record_is_refused_just_like_an_openalex_one(self):
        client = self._client()
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0)
        self.assertEqual(result["mismatched"], 1, "DataCite 的记录也必须过 metadata_guard")
        row = self.pack.db._conn.execute(
            "SELECT title, first_author_family, bib_json FROM works WHERE doi = ?",
            ("10.5555/delta",)).fetchone()
        bib = json.loads(row["bib_json"])
        self.assertTrue(bib.get("adopt_metadata_mismatch"))
        self.assertEqual(bib["adopt_metadata_mismatch_detail"]["code"],
                         "E_METADATA_MISMATCH")
        self.assertEqual(row["first_author_family"], "Ganel", "被拒的记录不许覆盖身份")
        self.assertNotIn("journal", bib, "被拒的记录连书目字段都不许落库")

    def test_an_openalex_two_hundred_with_zero_hits_stays_not_found(self):
        """兼容闸门：OpenAlex 用 200 回答了这一批，回退源未命中不改变结论。"""

        def handler(url: str):
            if _host_of(url) == "openalex":
                return 200, {"results": []}
            return 404, {}  # 旧测试里的 fake client 对不认识的 URL 就是这样

        client = _Client(handler)
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0)
        self.assertEqual(result["not_found"], 4)
        self.assertEqual(result["transient_errors"], 0)
        self.assertEqual(len(client.calls), 1, "整批零命中时不额外消耗回退源的请求")
        for row in self.pack.db._conn.execute("SELECT bib_json FROM works"):
            self.assertEqual(json.loads(row["bib_json"])["adopt_bib_enriched"],
                             "not_found")


# --------------------------------------------------------------------------- #
# 4. 凭证只去 OpenAlex
# --------------------------------------------------------------------------- #


class ApiKeyNeverLeavesOpenAlexTests(unittest.TestCase):
    KEY = "wave19-secret-key-0001"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pack = _Portable(Path(self._tmp.name))
        self.addCleanup(self.pack.close)
        for doi in ("10.5555/a", "10.5555/b", "10.5555/c"):
            self.pack.work(doi=doi, title="Paper %s" % doi[-1], rel="%s.pdf" % doi[-1])
        self._env = {}
        for name, value in (("OPENALEX_API_KEY", self.KEY),
                            ("CROSSREF_MAILTO", "wave19@example.invalid"),
                            ("OPENALEX_EMAIL", "wave19@example.invalid")):
            self._env[name] = os.environ.get(name)
            os.environ[name] = value
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for name, previous in self._env.items():
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous

    def test_only_the_openalex_host_carries_the_api_key(self):
        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 200, _openalex_payload("10.5555/a", "Paper a")
            if host == "crossref":
                return 200, _crossref_payload([])
            if host == "europepmc":
                return 200, _europepmc_payload(
                    [_europepmc_item("10.5555/b", "Paper b")])
            if host == "datacite":
                if "10.5555/c" in url:
                    return 200, _datacite_payload("10.5555/c", "Paper c")
                return 200, {"data": {}}
            return 404, {}

        client = _Client(handler)
        result = enrich_doi_bibliography(self.pack.db, "main", client=client,
                                         polite_delay=0)
        self.assertEqual(result["enriched"], 3)

        kinds = {_host_of(url) for url in client.calls}
        self.assertEqual(kinds, {"openalex", "crossref", "europepmc", "datacite"},
                         "这一条要把四个源全都打到，否则断言没有意义")

        with_key = [url for url in client.calls if self.KEY in url]
        self.assertTrue(with_key, "OpenAlex 必须真的带上 key")
        for url in with_key:
            self.assertIn("api.openalex.org", url, "key 只许出现在 OpenAlex 的 URL 里")

        for host in ("crossref", "europepmc", "datacite"):
            for url in client.hits({"crossref": CROSSREF_WORKS,
                                    "europepmc": EUROPEPMC_SEARCH,
                                    "datacite": DATACITE_DOIS}[host]):
                self.assertNotIn("api_key", url, "%s 的 URL 里出现了 api_key" % host)
                self.assertNotIn(self.KEY, url)

        # Crossref 走 Polite Pool 的方式是 mailto，不是任何形式的额度密钥。
        for url in client.hits(CROSSREF_WORKS):
            self.assertIn("mailto=", url)

    def test_b2_queries_never_leak_the_key_either(self):
        self.pack.work(doi=None, title="A study of relay behaviour", rel="tail.pdf")

        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 200, {"results": []}
            if host == "crossref":
                return 200, _crossref_payload([])
            if host == "europepmc":
                return 200, _europepmc_payload([])
            return 404, {}

        client = _Client(handler)
        resolve_missing_dois(self.pack.db, "main", client=client, polite_delay=0)
        for url in client.calls:
            if "api.openalex.org" in url:
                continue
            self.assertNotIn("api_key", url)
            self.assertNotIn(self.KEY, url)


# --------------------------------------------------------------------------- #
# 5. B2 —— 反查 DOI 的接力与熔断继承
# --------------------------------------------------------------------------- #


class B2RelayTests(unittest.TestCase):
    TITLE = "Deep learning for plant identification"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pack = _Portable(Path(self._tmp.name))
        self.addCleanup(self.pack.close)

    def _pending(self, rel="2019 - Deep learning for plant identification.pdf"):
        self.pack.work(doi=None, title=self.TITLE, rel=rel, family="Smith", year=2019)
        return rel

    def test_a_tripped_breaker_skips_openalex_and_crossref_answers(self):
        self._pending()

        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 429, {"error": "daily limit"}  # 不该被问到
            if host == "crossref":
                return 200, _crossref_payload([
                    _crossref_item("10.1234/right", self.TITLE, 2019)])
            return 200, _europepmc_payload([])

        client = _Client(handler)
        result = resolve_missing_dois(self.pack.db, "main", client=client,
                                      polite_delay=0, quota=QuotaState(
                                          openalex_tripped=True,
                                          openalex_reason="http_429"))
        self.assertEqual(client.hits("api.openalex.org"), [], "熔断后一条都不许打")
        self.assertEqual(result["resolved"], 1)
        self.assertTrue(result["openalex_quota_exhausted"])
        self.assertEqual(result["sources_used"]["crossref"], 1)

    def test_a_tripped_breaker_falls_all_the_way_to_europepmc(self):
        self._pending()

        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 429, {}
            if host == "crossref":
                return 200, _crossref_payload([])
            if host == "europepmc":
                return 200, _europepmc_payload([
                    _europepmc_item("10.1234/epmc", self.TITLE, 2019)])
            return 404, {}

        client = _Client(handler)
        tripped = QuotaState(openalex_tripped=True, openalex_reason="http_402")
        result = resolve_missing_dois(self.pack.db, "main", client=client,
                                      polite_delay=0, quota=tripped)
        self.assertEqual(client.hits("api.openalex.org"), [])
        self.assertEqual(result["resolved"], 1)
        self.assertEqual(result["sources_used"]["europepmc"], 1)
        evidence = self.pack.db._conn.execute(
            "SELECT evidence_json FROM identity_evidence ORDER BY id DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(json.loads(evidence["evidence_json"])["source"], "europepmc")

    def test_openalex_is_asked_first_and_the_gate_is_never_relaxed(self):
        self._pending()
        low_confidence = {"results": [{
            "doi": "https://doi.org/10.9/wrong",
            "title": "An unrelated paper about algae",
            "publication_year": 2020,
            "authorships": [{"author": {"display_name": "Doe, J"}}]}]}

        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 200, low_confidence
            if host == "crossref":
                return 200, _crossref_payload([])
            if host == "europepmc":
                # 标题对、年份对，但第一作者姓氏不同 → 仍然必须被拒。
                return 200, _europepmc_payload([
                    _europepmc_item("10.1234/other", self.TITLE, 2019, family="Doe")])
            return 404, {}

        client = _Client(handler)
        result = resolve_missing_dois(self.pack.db, "main", client=client,
                                      polite_delay=0)
        self.assertEqual([_host_of(url) for url in client.calls],
                         ["openalex", "crossref", "europepmc"],
                         "顺序必须是 OpenAlex → Crossref → Europe PMC")
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(result["unverified"], 1)
        row = self.pack.db._conn.execute("SELECT doi, bib_json FROM works").fetchone()
        self.assertIsNone(row["doi"])
        self.assertEqual(json.loads(row["bib_json"])["adopt_doi_lookup"], "unverified")

    def test_a_record_with_the_right_gate_is_accepted_from_europepmc(self):
        self._pending()

        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 200, {"results": []}
            if host == "crossref":
                return 200, _crossref_payload([])
            if host == "europepmc":
                return 200, _europepmc_payload([
                    _europepmc_item("10.1234/epmc", self.TITLE, 2019)])
            return 404, {}

        result = resolve_missing_dois(self.pack.db, "main", client=_Client(handler),
                                      polite_delay=0)
        self.assertEqual(result["resolved"], 1)
        row = self.pack.db._conn.execute("SELECT doi FROM works").fetchone()
        self.assertEqual(row["doi"], "10.1234/epmc")

    def test_every_source_transient_keeps_the_row_pending(self):
        self._pending()
        result = resolve_missing_dois(
            self.pack.db, "main", client=_Client(lambda url: (503, {})),
            polite_delay=0)
        self.assertEqual(result["resolved"], 0)
        self.assertEqual(result["not_found"], 0)
        self.assertGreaterEqual(result["transient_errors"], 1)
        row = self.pack.db._conn.execute("SELECT bib_json FROM works").fetchone()
        self.assertNotIn("adopt_doi_lookup", json.loads(row["bib_json"]))


# --------------------------------------------------------------------------- #
# 6. adopt.py —— B1 熔断，B2 继承
# --------------------------------------------------------------------------- #


class SharedBreakerAcrossPhasesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.pack = _Portable(Path(self._tmp.name))
        self.addCleanup(self.pack.close)
        self.pack.work(doi="10.5555/one", title="First known work", rel="one.pdf")
        self.pack.work(doi="10.5555/two", title="Second known work", rel="two.pdf")
        self.pack.work(doi=None, title="Deep learning for plant identification",
                       rel="three.pdf", year=2019)

    def test_b1_trips_and_b2_never_touches_openalex_again(self):
        def handler(url: str):
            host = _host_of(url)
            if host == "openalex":
                return 429, {"error": "Daily rate limit exceeded"}
            if host == "crossref":
                if "query.bibliographic" in url:
                    return 200, _crossref_payload([
                        _crossref_item("10.1234/right",
                                       "Deep learning for plant identification", 2019)])
                return 200, _crossref_payload([
                    _crossref_item("10.5555/one", "First known work"),
                    _crossref_item("10.5555/two", "Second known work")])
            return 200, _europepmc_payload([])

        client = _Client(handler)
        result = run_adoption(self.pack.db, self.pack.root, "main",
                              enrich_only=True, enrich_bib=True, resolve_doi=True,
                              write_report=False, http_client=client,
                              polite_delay=0)

        self.assertEqual(len(client.hits("api.openalex.org")), 1,
                         "B1 撞墙后 B2 不许再为每个标题各打一次 OpenAlex")
        self.assertEqual(result["enriched"], 2)
        self.assertEqual(result["resolved_dois"], 1)
        self.assertTrue(result["openalex_quota_exhausted"])
        self.assertEqual(result["openalex_quota_reason"], "http_429")
        self.assertEqual(result["sources_used"]["crossref"], 3)
        self.assertEqual(result["files_touched"], 0)

    def test_the_result_always_carries_the_quota_fields(self):
        healthy = _Client(lambda url: (200, {"results": [], "message": {"items": []},
                                             "resultList": {"result": []}}))
        result = run_adoption(self.pack.db, self.pack.root, "main",
                              enrich_only=True, enrich_bib=True, resolve_doi=False,
                              write_report=False, http_client=healthy,
                              polite_delay=0)
        self.assertIn("openalex_quota_exhausted", result)
        self.assertIn("sources_used", result)
        self.assertFalse(result["openalex_quota_exhausted"])
        self.assertEqual(sorted(result["sources_used"]),
                         ["crossref", "datacite", "europepmc", "openalex"])


# --------------------------------------------------------------------------- #
# 7. 前端契约（源码级）
# --------------------------------------------------------------------------- #


class PlanInspectorContextMenuTests(unittest.TestCase):
    def setUp(self):
        self.source = (UI / "components" / "PlanInspector.tsx").read_text(encoding="utf-8")
        self.page = read_page_source(UI / "pages" / "LibraryPage.tsx")

    def test_the_dialog_wires_the_one_shared_context_menu(self):
        for needle in ("useContextMenu",
                       "<ContextMenu menu={menu} onClose={closeMenu} />",
                       "openMenu(event, actionMenu(action)",
                       "openMenu(event, reviewMenu(item)"):
            self.assertIn(needle, self.source, "PlanInspector 缺少 %s" % needle)

    def test_the_review_rows_can_open_the_conflicting_target_too(self):
        for label in ("打开 PDF", "在资源管理器打开所在文件夹", "打开冲突目标 PDF",
                      "打开目标所在文件夹", "复制完整路径", "复制文件名",
                      "复制标题", "复制 DOI"):
            self.assertIn('t("%s")' % label, self.source, "「需人工处理」菜单缺少 %s" % label)
        # 冲突目标用的是 PlanReviewItem.target（planner 里 E_TARGET_EXISTS 的字段名）。
        self.assertIn("item.target", self.source)
        self.assertIn("onDoubleClick={() => openPdf(item.path)}", self.source)

    def test_the_action_rows_have_their_own_read_only_menu(self):
        for label in ("打开源文件 PDF", "在资源管理器打开源文件所在文件夹",
                      "打开目标所在文件夹", "复制源完整路径", "复制目标完整路径",
                      "复制 DOI"):
            self.assertIn('t("%s")' % label, self.source, "「动作明细」菜单缺少 %s" % label)
        self.assertIn("onContextMenu={(event) =>", self.source)
        self.assertIn("<Ellipsis size={14} />", self.source)

    def test_escape_closes_the_menu_before_it_closes_the_dialog(self):
        start = self.source.index("if (event.key !== \"Escape\") return;")
        block = self.source[start:start + 460]
        guard = block.index("if (menu)")
        cancel = block.index("onCancel();")
        self.assertLess(guard, cancel,
                        "Escape 必须先判断菜单是否打开，再决定要不要关审批弹窗")
        self.assertIn("closeMenu();", block[:cancel])
        self.assertIn("event.stopPropagation();", block[:cancel])

    def test_the_backdrop_only_dismisses_on_the_backdrop_itself(self):
        self.assertIn("if (event.target === event.currentTarget) onCancel();", self.source,
                      "菜单项是 portal 渲染的，但仍在这个 React 子树里；不比对 target 就会"
                      "点一下菜单就把审批窗关掉")

    def test_the_menu_cannot_rename_move_or_delete_anything(self):
        # ADR-0003：菜单只读。这条断言就是那句话的可执行版本。
        for forbidden in ('id: "delete', 'id: "rename', 'id: "move', 'id: "trash'):
            self.assertNotIn(forbidden, self.source,
                             "审批弹窗的右键菜单里出现了会改动文件的入口：%s" % forbidden)

    def test_the_page_passes_the_read_only_callbacks_through(self):
        tail = self.page[self.page.index("<PlanInspector"):]
        block = tail[:tail.index("/>")]
        self.assertIn("onOpenFile={openFile}", block)
        self.assertIn("onOpenDir={openDir}", block)

    def test_the_two_new_props_are_optional(self):
        block = self.source[self.source.index("interface Props {"):]
        block = block[:block.index("}\n\nfunction")]
        self.assertIn("onOpenFile?: (relPath: string) => void;", block)
        self.assertIn("onOpenDir?: (relPath: string) => void;", block)


class TranslationCoverageTests(unittest.TestCase):
    NEW_KEYS = (
        "打开冲突目标 PDF",
        "打开目标所在文件夹",
        "打开源文件 PDF",
        "在资源管理器打开源文件所在文件夹",
        "复制源完整路径",
        "复制目标完整路径",
        "OpenAlex 额度已限流 · 免费源接力",
        "OpenAlex 额度已限流，已自动切换免费源（Crossref / Europe PMC / DataCite）接力完成",
    )

    def setUp(self):
        self.dictionary = (UI / "i18n" / "en.ts").read_text(encoding="utf-8")

    def test_every_new_label_has_an_english_line(self):
        for key in self.NEW_KEYS:
            self.assertIn('"%s":' % key, self.dictionary, "en.ts 缺少 %s" % key)

    def test_the_stylesheet_keeps_the_trailing_column_narrow(self):
        css = (UI / "styles" / "library.css").read_text(encoding="utf-8")
        self.assertIn(".table .c-menu", css)
        start = css.index(".table .c-menu {")
        rule = css[start:css.index("}", start)]
        self.assertIn("width: 44px;", rule, "行末 ⋯ 列只许占 44px，不许挤掉路径列")


# --------------------------------------------------------------------------- #
# 8. 防泄露
# --------------------------------------------------------------------------- #


class NoPersonalPaths(unittest.TestCase):
    """本波新增/修改的仓库文件里不得出现开发机真实路径。"""

    FILES = (
        SRC / "litman" / "adoption" / "enrich.py",
        SRC / "litman" / "adoption" / "adopt.py",
        SRC / "litman" / "server" / "library_adopt_api.py",
        Path(__file__).resolve(),
        UI / "types.ts",
        UI / "i18n" / "en.ts",
        UI / "components" / "PlanInspector.tsx",
        UI / "pages" / "LibraryPage.tsx",
        UI / "styles" / "library.css",
    )

    def test_no_leaks(self):
        for path in self.FILES:
            self.assertTrue(path.is_file(), path)
            text = read_page_source(path)
            for fragment in LEAK_PATTERNS:
                with self.subTest(path=path.name, fragment=fragment):
                    self.assertNotIn(fragment, text)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
