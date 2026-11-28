"""V2-T1 集成测试：引擎迁入后的四件事必须同时成立。

这一票把 DOFE 从「独立目录 + 隐藏数据目录」改成「包内引擎 + 便携根」，
风险不在单个函数，而在几处**约定**能不能同时守住：

1. 存储收编（ADR-0001）——配置/缓存/日志必须落在便携根的既有子目录里，
   不能再冒出第八个 `.doi_finder_data/`；密钥不许进 JSON。
2. 双模式与共享代理（Q11 / ADR-0003）——`workflow_mode` / `proxy_url` 可读写、
   旧 settings.json 仍然能读、带密码的代理串被拒。
3. 交接契约（ADR-0002）——`BibRecord` 的字段规范、姓氏抽取、类型映射、
   与 `WorkTarget` 的对接、批次 JSON 往返。
4. 外挂降级——没有 GROBID 时 PDF 导入照样出条目；代理只武装本进程的 opener，
   不动系统代理、不削弱 TLS。

全部离线：不发起任何真实外部请求，PDF 在临时目录里用 pymupdf 现生成。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman import portable  # noqa: E402
from litman.acquisition import sources  # noqa: E402
from litman.discovery import DOFE_v6  # noqa: E402
from litman.discovery import bib_record as br  # noqa: E402
from litman.discovery import doi_pdf_source, doi_service, doi_storage  # noqa: E402
from litman.discovery.doi_session import Entry, Session  # noqa: E402
from litman.portable import (  # noqa: E402
    PortableConfig,
    PortableError,
    init_portable_root,
)
from litman.validation import WorkTarget  # noqa: E402


class _TempRootMixin(unittest.TestCase):
    """每个用例一个临时便携根，并保证全局绑定在结束后复原。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "portable"
        self.paths = init_portable_root(self.root)

        saved_root = doi_storage._ROOT_STATE["root"]
        self.addCleanup(lambda: doi_storage._ROOT_STATE.__setitem__("root", saved_root))
        doi_storage.bind_portable_paths(self.paths)


class PortableStorageTests(_TempRootMixin):
    """ADR-0001：DOFE 的配置/缓存/日志全部收编进既有 7 个子目录。"""

    def test_bind_maps_three_paths_into_existing_subdirs(self):
        mapping = doi_storage.bind_portable_paths(self.paths)
        self.assertEqual(mapping["config"], self.root / "config" / "dofe_settings.json")
        self.assertEqual(mapping["cache"], self.root / "cache" / "dofe_metadata.json")
        self.assertEqual(mapping["log"], self.root / "logs" / "dofe_technical.log")
        self.assertTrue(doi_storage.is_bound())

    def test_settings_cache_and_log_all_land_in_portable_root(self):
        cfg = doi_service.Settings()
        # 默认输出目录也必须在便携根里，否则冻结 EXE 会往只读目录写报告。
        self.assertEqual(Path(cfg.output_dir).resolve(),
                         (self.root / "reports" / "dois").resolve())
        self.assertEqual(Path(cfg.cache_path).resolve(),
                         (self.root / "cache" / "dofe_metadata.json").resolve())

        doi_service.save_settings(cfg)
        cache = doi_storage.MetadataCache()
        cache.put("crossref:10.1000/x", {"message": {"items": [{"DOI": "10.1000/x"}]}})
        self.assertTrue(cache.save())
        doi_storage.TechLog().event("finish", count=3)

        for rel in ("config/dofe_settings.json", "cache/dofe_metadata.json",
                    "logs/dofe_technical.log"):
            self.assertTrue((self.root / rel).is_file(), rel)

        self.assertEqual(doi_service.load_settings().email, cfg.email)
        self.assertIsNotNone(doi_storage.MetadataCache().get("crossref:10.1000/x"))

    def test_no_doi_finder_data_directory_anywhere(self):
        doi_service.save_settings(doi_service.Settings())
        cache = doi_storage.MetadataCache()
        cache.put("k", {"message": {"items": []}})
        cache.save()
        doi_storage.TechLog().event("start")

        strays = [p for p in self.root.rglob(".doi_finder_data")]
        self.assertEqual(strays, [], "便携根下出现了 .doi_finder_data/")
        # 源码树里也不许有：那会污染仓库并随打包一起走。
        src_tree = SOURCE / "src"
        self.assertEqual([p for p in src_tree.rglob(".doi_finder_data")], [])

    def test_unbound_storage_never_writes_into_the_source_tree(self):
        doi_storage._ROOT_STATE["root"] = doi_storage._UNBOUND_ROOT
        self.assertFalse(doi_storage.is_bound())
        self.assertNotIn(SOURCE / "src", doi_storage.portable_root().parents)
        self.assertNotIn(".doi_finder_data", str(doi_storage.portable_root()))
        self.assertEqual(doi_storage.portable_root(), doi_storage._UNBOUND_ROOT)

    def test_sensitive_key_is_refused_before_it_reaches_the_file(self):
        @dataclass
        class LeakySettings(doi_service.Settings):
            api_key: str = "sk-should-never-be-persisted"

        target = doi_storage.config_file()
        with self.assertRaises(ValueError) as caught:
            doi_service.save_settings(LeakySettings())
        self.assertIn("api_key", str(caught.exception))
        self.assertFalse(target.exists(), "校验失败却写出了配置文件")

    def test_settings_json_carries_no_secret_shaped_field(self):
        doi_service.save_settings(doi_service.Settings())
        payload = json.loads(doi_storage.config_file().read_text(encoding="utf-8"))
        self.assertEqual(portable.find_sensitive(payload), [])


class WorkflowAndProxyConfigTests(unittest.TestCase):
    """Q11 / ADR-0003：双模式与共享代理的读写规则。"""

    def test_defaults_are_two_stage_and_system_proxy(self):
        cfg = PortableConfig()
        self.assertEqual(cfg.workflow_mode, "two-stage")
        self.assertIsNone(cfg.proxy_url)

    def test_round_trip_through_settings_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = init_portable_root(Path(tmp) / "root")
            cfg = PortableConfig(workflow_mode="unattended",
                                 proxy_url="http://127.0.0.1:7890")
            portable.save_config(paths, cfg)
            again = portable.load_config(paths)
            self.assertEqual(again.workflow_mode, "unattended")
            self.assertEqual(again.proxy_url, "http://127.0.0.1:7890")

    def test_legacy_settings_without_new_keys_still_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = init_portable_root(Path(tmp) / "root")
            legacy = {"temp_max_bytes": 1048576, "temp_max_age_days": 3,
                      "temp_single_file_max_bytes": None, "legacy_part_max_age_hours": 12,
                      "source_order": ["openalex"], "libraries": {"physics": "D:/p"}}
            paths.settings.write_text(json.dumps(legacy), encoding="utf-8")
            cfg = portable.load_config(paths)
            self.assertEqual(cfg.workflow_mode, "two-stage")
            self.assertIsNone(cfg.proxy_url)
            self.assertEqual(cfg.source_order, ["openalex"])
            self.assertEqual(cfg.temp_max_age_days, 3)

    def test_proxy_url_with_embedded_credentials_is_refused(self):
        for bad in ("http://user:pass@127.0.0.1:7890", "https://token@proxy:8080"):
            with self.subTest(bad=bad):
                with self.assertRaises(PortableError) as caught:
                    PortableConfig(proxy_url=bad)
                self.assertEqual(caught.exception.code, "E_CONFIG_PROXY_SECRET")

    def test_non_http_proxy_scheme_is_refused(self):
        with self.assertRaises(PortableError) as caught:
            PortableConfig(proxy_url="socks5://127.0.0.1:1080")
        self.assertEqual(caught.exception.code, "E_CONFIG_PROXY")

    def test_unknown_workflow_mode_is_refused(self):
        with self.assertRaises(PortableError) as caught:
            PortableConfig(workflow_mode="auto")
        self.assertEqual(caught.exception.code, "E_CONFIG_WORKFLOW_MODE")

    def test_empty_proxy_means_follow_the_system(self):
        self.assertIsNone(PortableConfig(proxy_url="").proxy_url)
        self.assertIsNone(PortableConfig.from_dict({"proxy_url": ""}).proxy_url)


class TransportProxyTests(unittest.TestCase):
    """代理只武装本进程的 opener：不改全局环境、不削弱 TLS。"""

    def test_transport_without_proxy_keeps_the_default_opener(self):
        transport = sources.HttpTransport()
        self.assertIsNone(transport.proxy_url)
        self.assertIsNone(transport._opener)

    def test_transport_with_proxy_builds_a_proxy_handler(self):
        transport = sources.HttpTransport(proxy_url="http://127.0.0.1:7890")
        self.assertEqual(transport.proxy_url, "http://127.0.0.1:7890")
        self.assertIsNotNone(transport._opener)
        handlers = [type(h).__name__ for h in transport._opener.handlers]
        self.assertIn("ProxyHandler", handlers)
        # 默认 HTTPSHandler 仍在：证书校验没有被 stubbed 成 unverified。
        self.assertIn("HTTPSHandler", handlers)
        for handler in transport._opener.handlers:
            context = getattr(handler, "_context", None)
            if context is not None:
                self.assertTrue(context.check_hostname)
                self.assertNotEqual(context.verify_mode, 0)

    def test_transport_proxy_does_not_touch_environment(self):
        before = {k: v for k, v in os.environ.items() if "proxy" in k.lower()}
        sources.HttpTransport(proxy_url="http://127.0.0.1:7890")
        after = {k: v for k, v in os.environ.items() if "proxy" in k.lower()}
        self.assertEqual(before, after)
        self.assertEqual(os.environ.get("PYTHONHTTPSVERIFY"), before.get("PYTHONHTTPSVERIFY"))

    def test_transport_rejects_credential_bearing_proxy(self):
        with self.assertRaises(PortableError):
            sources.HttpTransport(proxy_url="http://u:p@127.0.0.1:7890")

    def test_api_client_assembles_its_own_opener(self):
        """无系统代理的环境（Mihomo TUN 等）下，urllib 会省略空 ProxyHandler。

        所以未配代理时只能断言「没挂代理 + 仍有 HTTPSHandler」，不能断言
        ProxyHandler 一定存在：那是环境相关，不是产品行为。
        """
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache" / "metadata.json"
            plain = DOFE_v6.ApiClient("", 0.0, 1.0, cache)
            self.assertIsNone(plain.proxy_url)
            names = [type(h).__name__ for h in plain.opener.handlers]
            self.assertIn("HTTPSHandler", names, "默认 TLS 校验处理器必须还在")

            proxied = DOFE_v6.ApiClient("", 0.0, 1.0, cache,
                                        proxy_url="http://127.0.0.1:7890")
            self.assertEqual(proxied.proxy_url, "http://127.0.0.1:7890")
            proxy_handlers = [h for h in proxied.opener.handlers
                              if type(h).__name__ == "ProxyHandler"]
            self.assertEqual(len(proxy_handlers), 1, "配了代理就必须挂上 ProxyHandler")
            self.assertEqual(proxy_handlers[0].proxies.get("http"), proxied.proxy_url)
            self.assertEqual(proxy_handlers[0].proxies.get("https"), proxied.proxy_url)
            self.assertIn("HTTPSHandler", [type(h).__name__ for h in proxied.opener.handlers],
                          "挂了代理也不能丢掉默认 TLS 校验")

    def test_client_cache_is_keyed_by_proxy(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache" / "metadata.json"
            one = DOFE_v6.client_for("a@b.c", 0.0, 1.0, cache, 1, 1,
                                     proxy_url="http://127.0.0.1:7890")
            two = DOFE_v6.client_for("a@b.c", 0.0, 1.0, cache, 1, 1,
                                     proxy_url="http://127.0.0.1:7890")
            other = DOFE_v6.client_for("a@b.c", 0.0, 1.0, cache, 1, 1)
            self.assertIs(one, two)
            self.assertIsNot(one, other)


class BibRecordContractTests(unittest.TestCase):
    """ADR-0002：结构化交接契约。"""

    def test_record_defaults_and_validation(self):
        record = br.BibRecord()
        self.assertIsNone(record.doi)
        self.assertEqual(record.confirmation_status, "review")
        self.assertEqual(record.kind, "ARTICLE")
        self.assertEqual(record.authors, ())
        self.assertIsNone(record.first_author_family)
        self.assertFalse(record.is_confirmed)

        with self.assertRaises(ValueError):
            br.BibRecord(confirmation_status="maybe")
        with self.assertRaises(ValueError):
            br.BibRecord(kind="JOURNAL")
        with self.assertRaises(ValueError):
            br.BibRecord(tier="D")
        with self.assertRaises(ValueError):
            br.BibRecord(decided_by="robot")

    def test_doi_is_normalized_and_never_invented(self):
        self.assertEqual(br.BibRecord(doi="https://doi.org/10.1145/ABC.DEF").doi,
                         "10.1145/abc.def")
        self.assertEqual(br.BibRecord(doi="DOI: 10.1000/XyZ").doi, "10.1000/xyz")
        self.assertIsNone(br.BibRecord(doi="").doi)
        self.assertIsNone(br.BibRecord(doi=None).doi)

    def test_extract_first_author_family(self):
        cases = [
            ("Smith, John", "Smith"),
            ("John Smith", "Smith"),
            ("Smith J.", "Smith"),
            ("Smith, J., Brown, K., & Doe, A", "Smith"),
            ("Smith AB, Brown CD", "Smith"),
            ("Li Wu", "Wu"),                       # 末段以大写开头但是姓，不是缩写
            ("J. Smith", "Smith"),
            ("John SMITH", "SMITH"),               # 全大写姓不能被当成缩写剥掉
            (["Doe, Jane", "Roe, R."], "Doe"),
            ([{"family": "O'Neil", "given": "Kate"}], "O'Neil"),
            ([{"literal": "GTEx Consortium"}], "GTEx Consortium"),
            ("张三", "张三"),
            ("王, 小明", "王"),
        ]
        for given, expected in cases:
            with self.subTest(given=given):
                self.assertEqual(br.extract_first_author_family(given), expected)

    def test_missing_author_yields_none_not_a_placeholder(self):
        for empty in (None, "", "   ", [], (), [{}], [{"family": ""}], "Dr."):
            with self.subTest(empty=empty):
                self.assertIsNone(br.extract_first_author_family(empty))
        # 缺作者时记录里也不能出现占位串——下游宁可走"待核实"，也不该拿到假姓氏。
        record = br.BibRecord(title="No author recorded")
        self.assertIsNone(record.first_author_family)
        self.assertEqual(record.authors, ())
        self.assertNotIn("unknown", json.dumps(record.to_dict()).casefold())

    def test_map_dofe_kind(self):
        self.assertEqual(br.map_dofe_kind("book"), "BOOK")
        self.assertEqual(br.map_dofe_kind("monograph"), "BOOK")
        self.assertEqual(br.map_dofe_kind("book-chapter"), "CHAPTER")
        self.assertEqual(br.map_dofe_kind("chapter"), "CHAPTER")
        self.assertEqual(br.map_dofe_kind("journal-article"), "ARTICLE")
        self.assertEqual(br.map_dofe_kind("thesis"), "ARTICLE")
        self.assertEqual(br.map_dofe_kind(""), "ARTICLE")
        self.assertEqual(br.map_dofe_kind(None), "ARTICLE")

    def _session(self):
        session = Session()
        refs = [
            DOFE_v6.make_reference("1", "Smith, J. (2018). A comprehensive overview of genetic research. Journal."),
            DOFE_v6.make_reference("2", "Doe, K. (2020). An entirely different study. Journal."),
            DOFE_v6.make_reference("3", "Roe, R. (2021). A third paper. Journal."),
        ]
        session.replace(refs)
        confirmed, review, skipped = session.entries
        confirmed.status = "AUTO_CONFIRMED"
        confirmed.decided_by = ""
        confirmed.result = DOFE_v6.Result("1", "已确认", "10.1234/ABC", 95, "Crossref",
                                          "A comprehensive overview of genetic research",
                                          "Smith, J", "", "")
        confirmed.candidates = [{
            "doi": "10.1234/abc",
            "title": "A comprehensive overview of genetic research",
            "authors": [{"family": "Smith", "given": "John"}],
            "year": 2018, "venue": "Journal of Genetics", "volume": "12", "page": "1-9",
            "kind": "journal-article",
        }]
        review.status = "REVIEW"
        review.candidates = [{
            "doi": "10.5555/review",
            "title": "An entirely different study",
            "authors": [{"family": "Doe", "given": "Kate"}],
            "year": 2020, "kind": "journal-article",
        }]
        skipped.status = "NOT_FOUND"
        skipped.skip = True
        return session

    def test_session_to_bib_records_keeps_order_and_status(self):
        records = br.session_to_bib_records(self._session())
        self.assertEqual(len(records), 2, "被标记 skip 的条目不该混进交接批次")
        self.assertEqual([r.confirmation_status for r in records], ["confirmed", "review"])
        self.assertEqual(records[0].doi, "10.1234/abc")
        self.assertEqual(records[0].title, "A comprehensive overview of genetic research")
        self.assertEqual(records[0].first_author_family, "Smith")
        self.assertEqual(records[0].year, 2018)
        self.assertEqual(records[0].journal, "Journal of Genetics")
        self.assertEqual(records[0].volume, "12")
        self.assertEqual(records[0].pages, "1-9")
        self.assertEqual(records[0].kind, "ARTICLE")
        self.assertEqual(records[0].decided_by, "auto")
        self.assertEqual(records[0].tier, "A")
        self.assertEqual(records[1].tier, "C")

    def test_only_confirmed_filters_out_everything_else(self):
        session = self._session()
        self.assertEqual(len(br.session_to_bib_records(session, only_confirmed=True)), 1)
        self.assertTrue(all(r.is_confirmed for r in
                            br.session_to_bib_records(session, only_confirmed=True)))

    def test_direct_doi_tier_when_the_citation_carries_it(self):
        session = Session()
        ref = DOFE_v6.make_reference(
            "1", "Smith, J. (2019). A paper on science. Science. https://doi.org/10.1145/3287560.3287566")
        session.replace([ref])
        entry = session.entries[0]
        entry.status = "AUTO_CONFIRMED"
        entry.result = DOFE_v6.Result("1", "已确认", "10.1145/3287560.3287566", 100,
                                      "Crossref", "A paper on science", "Smith, J", "", "")
        record = br.session_to_bib_records(session)[0]
        self.assertEqual(record.decided_by, "direct_doi")
        self.assertEqual(record.tier, "DIRECT")

    def test_bib_record_maps_to_work_target(self):
        record = br.BibRecord(doi="10.1234/ABC", title="T", first_author_family="Smith",
                              year=2018, kind="CHAPTER", isbn="978-3-16", edition="2")
        target = br.bib_record_to_work_target(record)
        self.assertIsInstance(target, WorkTarget)
        self.assertEqual(target.doi, "10.1234/abc")
        self.assertEqual((target.title, target.first_author_family, target.year),
                         ("T", "Smith", 2018))
        self.assertEqual((target.kind, target.isbn, target.edition),
                         ("CHAPTER", "978-3-16", "2"))

    def test_empty_doi_becomes_none_for_work_target(self):
        target = br.bib_record_to_work_target(br.BibRecord(title="No DOI here"))
        self.assertIsNone(target.doi)

    def test_batch_json_round_trip(self):
        records = br.session_to_bib_records(self._session())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "batch" / "records.json"
            br.save_bib_batch(records, path)
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "lm.bib_batch.v1")
            self.assertEqual(payload["count"], len(records))
            self.assertFalse(list(path.parent.glob("*.tmp")), "临时文件没有被替换掉")

            loaded = br.load_bib_batch(path)
            self.assertEqual(len(loaded), len(records))
            for before, after in zip(records, loaded):
                self.assertEqual(before, after)
                self.assertIsInstance(after.authors, tuple)

    def test_batch_with_wrong_schema_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text(json.dumps({"schema": "lm.bib_batch.v9", "records": []}),
                            encoding="utf-8")
            with self.assertRaises(ValueError):
                br.load_bib_batch(path)


class PdfImportDegradesGracefullyTests(unittest.TestCase):
    """没有 GROBID 时，PDF 导入必须给出条目而不是崩溃。"""

    # ≥6 条才过得了 find_section 的「标题后面确实跟着参考文献」这一关。
    ENTRIES = [
        "Abbott JR, Bell K. Alpha assembly of chromatin domains in dividing cells. J Test Biol 2019; 12(3): 101-110.",
        "Bianchi M. Beta signalling in the root meristem of Arabidopsis plants. Plant Test 2018; 5: 21-29.",
        "Chen W, Diaz R. Gamma phase separation of nuclear proteins in vitro. Cell Test 2020; 33(2): 45-58.",
        "Dubois P. Delta folding kinetics of small globular proteins. J Mol Test 2017; 9: 301-312.",
        "Evans T, Frank H. Epsilon transport across lipid membranes. Biophys Test 2021; 44(1): 7-19.",
        "Fischer L. Zeta potential measurements of colloidal suspensions. Colloid Test 2016; 2: 88-96.",
        "Gupta S, Haas D. Eta pathway reconstruction in engineered strains. Metab Test 2015; 11(4): 233-241.",
        "Hansen B. Theta rhythm analysis during slow wave sleep. Neuro Test 2014; 7: 55-63.",
        "Ivanov K. Iota receptor binding assays for cardiac tissue. Biochem Test 2013; 3: 145-152.",
        "Jensen O, Kraus M. Kappa chain assembly in plasma cells. Immunol Test 2012; 8(2): 67-75.",
    ]

    @classmethod
    def setUpClass(cls):
        try:
            import pymupdf
        except ModuleNotFoundError:
            raise unittest.SkipTest("缺少 pymupdf，跳过 PDF 导入测试")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.pdf = Path(cls._tmp.name) / "with_refs.pdf"
        doc = pymupdf.open()
        page = doc.new_page(width=595, height=842)
        y = 60.0
        page.insert_text((40, y), "References", fontsize=11, fontname="helv")
        y += 26
        for item in cls.ENTRIES:
            words, line, lines = item.split(), "", []
            for word in words:
                if len(line) + len(word) + 1 > 90 and line:
                    lines.append(line)
                    line = word
                else:
                    line = (line + " " + word).strip()
            if line:
                lines.append(line)
            for index, text in enumerate(lines):
                page.insert_text((40 if index == 0 else 48, y), text,
                                 fontsize=9, fontname="helv")
                y += 12
            y += 4
        doc.save(str(cls.pdf))
        doc.close()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_load_pdf_without_grobid_still_returns_entries(self):
        imp = doi_pdf_source.load_pdf(self.pdf, use_grobid=False)
        self.assertEqual(imp.status, "ok")
        self.assertTrue(imp.degraded, "use_grobid=False 应被标记为降级")
        self.assertEqual(len(imp.entries), len(self.ENTRIES))
        self.assertTrue(all(e.ref.title for e in imp.entries), [e.ref.title for e in imp.entries])
        self.assertTrue(all(e.raw.strip() for e in imp.entries))

    def test_degrades_when_grobid_endpoint_is_dead(self):
        # 指向必然连不上的端口：不能抛，只能降级。
        imp = doi_pdf_source.load_pdf(self.pdf, use_grobid=True,
                                      base="http://127.0.0.1:1")
        self.assertEqual(imp.status, "ok")
        self.assertTrue(imp.degraded)
        self.assertTrue(imp.entries)

    def test_tiers_are_one_of_a_b_c(self):
        imp = doi_pdf_source.load_pdf(self.pdf, use_grobid=False)
        self.assertTrue({e.tier for e in imp.entries} <= {"A", "B", "C"})
        counts = doi_pdf_source.tier_counts(imp)
        self.assertEqual(sum(counts.values()), len(imp.entries))


if __name__ == "__main__":
    unittest.main()
