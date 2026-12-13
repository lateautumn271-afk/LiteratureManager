"""V4.0 Wave 36A：Stage-2 中文 L1 合法 OA 源（NCPSSD + PubScholar）。

这一波把"没有 DOI 的中文文献"从**查源**到**归档**补齐，同时一条英文链路都不许
拖慢。因此验收分五块，每块钉住一条会被人真实踩到的边界：

1. **客户端**：JSON / HTML 两种响应都能解析出题名、作者、年份、刊名卷期页、
   平台标识与公开 PDF 直链；403 / 429 / 验证码页 / 登录页都只回结构化状态
   （``HTTP_ERROR`` / ``RATE_LIMITED`` / ``CAPTCHA_REQUIRED`` / ``LOGIN_REQUIRED``），
   不抛异常、不绕过、不伪造 Cookie；白名单域之外的 PDF 链接一律丢弃。
2. **补全闸门**：题名 ≥0.90 + 完整中文首作者命中 + 年份一致才升格
   ``confirmed / auto / A``，且**只补空位**；单字姓 ``张`` 永远不够；中置信只把
   最多 5 条候选带出去，记录保持 ``review``。
3. **Stage-1**：粘一条 GB/T 7714 中文引文 → 经 ``cn_sources`` 补全成 ``confirmed``
   并带上 ``external_ids["ncpssd"]``；``offline=True`` 时零外网请求。
4. **Stage-2**：纯英文目标在中文适配器上**零请求**跳过；无 DOI 中文条目走进
   ``run_pipeline`` 后由 ``ncpssd`` 下到中文 PDF → ``pdf_tech`` + 中文身份闸门通过
   → 按 ``zh_pinyin`` 目录归档 ``SUCCESS``；知网独家（无公开全文）干净失败并带
   完整元数据进入未完成清单；命中验证码只留 ``CAPTCHA_REQUIRED`` 记录。
5. **L1/L2 红线**：``scihub`` 恒排链尾且默认关闭，``ncpssd`` / ``pubscholar``
   排在它之前，且未穷尽 L1 时 L2 一个请求都不发。

全程离线：HTTP 层注入假客户端 / 本地假 PDF 服务，PDF 解析用假后端，零外网、
零 ``ResourceWarning``。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
for _entry in (str(REPO), str(SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from litman.acquisition import builtin_sources  # noqa: E402
from litman.acquisition import cn_oa  # noqa: E402
from litman.acquisition import source_registry as reg  # noqa: E402
from litman.acquisition.sources import (  # noqa: E402
    LastResortShadowAdapter,
    SourceChain,
)
from litman.db import Database  # noqa: E402
from litman.discovery import cn_sources  # noqa: E402
from litman.discovery.bib_record import BibRecord  # noqa: E402
from litman.pipeline.orchestrator import execute_bib_records, run_discovery  # noqa: E402
from litman.portable import LAST_RESORT_SOURCES, PortableConfig, init_portable_root  # noqa: E402
from litman.reporting import export_unresolved_manifest  # noqa: E402
from litman.validation.identity import cn_author_hit, extract_cn_first_author  # noqa: E402

TITLE = "深度学习在教学设计中的应用研究"
AUTHOR = "张三"
OTHER_AUTHOR = "李四"
JOURNAL = "教育研究"
INSTITUTION = "北京师范大学"
YEAR = 2023

NCPSSD_JSON = json.dumps({
    "code": 200,
    "data": {
        "total": 2,
        "list": [
            {"articleId": "NCPSSD2023001",
             "title": TITLE,
             "author": "%s;%s" % (AUTHOR, OTHER_AUTHOR),
             "year": "2023",
             "journal": JOURNAL,
             "volume": "45",
             "issue": "3",
             "pages": "12-25",
             "detailUrl": "https://www.ncpssd.cn/Literature/article/NCPSSD2023001",
             "pdfUrl": "https://www.ncpssd.cn/pdf/NCPSSD2023001.pdf"},
            {"articleId": "NCPSSD2019009",
             "title": "另一个完全不同的题目",
             "author": "王五",
             "year": "2019"},
        ],
    },
}, ensure_ascii=False)

PUB_SCHOLAR_HTML = """<!doctype html><html><body>
<ul class="search-list">
  <li class="result-item">
    <a href="https://www.pubscholar.cn/paper/PS2024A1">人工智能赋能教育评价研究</a>
    <span>作者：李四，王五</span>
    <span>教育研究 2024年第3期</span>
    <a href="https://www.pubscholar.cn/files/PS2024A1.pdf">全文 PDF</a>
  </li>
  <li class="result-item">
    <a href="https://www.pubscholar.cn/paper/PS2018X">与本次检索无关的旧文</a>
    <span>作者：赵六</span><span>2018年</span>
  </li>
</ul></body></html>"""

CAPTCHA_PAGE = "<html><body><h1>请完成安全验证</h1><div>拖动滑块 captcha</div></body></html>"
LOGIN_PAGE = "<html><body><h1>请先登录</h1><a href='/login'>登录后查看</a></body></html>"


# --------------------------------------------------------------------------- #
# 假 HTTP 层：只回固定响应并计数（零外网、零 socket）
# --------------------------------------------------------------------------- #
class _FakeHttp:
    """``http_get(url, headers, timeout)`` 的替身：按顺序回放预设响应。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list = []

    def __call__(self, url, headers=None, timeout=None):
        self.calls.append(url)
        if not self.responses:
            return 200, b"", ""
        item = self.responses.pop(0)
        if isinstance(item, tuple):
            status, body = item[0], item[1]
            return status, str(body or "").encode("utf-8"), ""
        return 200, str(item).encode("utf-8"), ""


class _CountingTransport:
    """传输层替身：任何请求都算违规，同时把调用次数记下来。"""

    mode = "COUNTING"
    enabled = True

    def __init__(self):
        self.calls: list = []

    def fetch_bytes(self, url, *, headers=None, max_bytes=None):
        self.calls.append(url)
        raise AssertionError("英文目标不该碰中文源：%s" % url)

    def open_stream(self, url, headers=None):
        self.calls.append(url)
        raise AssertionError("英文目标不该碰中文源：%s" % url)


class _FakeClient:
    """中文检索客户端替身：给定命中列表，绝不联网。"""

    def __init__(self, name="ncpssd", hits=(), code="OK", detail=""):
        self.name = name
        self.hits = list(hits)
        self.calls: list = []
        self.last_state = SimpleNamespace(code=code, detail=detail, http_status=200)

    def search(self, title, *, author="", year=None):
        self.calls.append((title, author, year))
        return list(self.hits)

    def detail_url_of(self, platform_id):
        return "https://www.ncpssd.cn/Literature/article/%s" % platform_id


def hit(**fields) -> cn_sources.CnMetadataCandidate:
    return cn_sources.CnMetadataCandidate(**fields)


# --------------------------------------------------------------------------- #
# 1. 客户端：解析与安全降级
# --------------------------------------------------------------------------- #
class NcpssdClientTests(unittest.TestCase):
    def client(self, responses):
        return cn_sources.NcpssdClient(http_get=_FakeHttp(responses),
                                       min_interval=0)

    def test_json_response_yields_every_field(self):
        client = self.client([(200, NCPSSD_JSON)])
        [best, other] = client.search(TITLE, author=AUTHOR, year=YEAR)
        self.assertEqual(best.title, TITLE)
        self.assertEqual(best.authors, (AUTHOR, OTHER_AUTHOR))
        self.assertEqual(best.first_author_family, AUTHOR)
        self.assertEqual(best.year, YEAR)
        self.assertEqual(best.journal, JOURNAL)
        self.assertEqual((best.volume, best.issue, best.pages), ("45", "3", "12-25"))
        self.assertEqual(best.ncpssd_id, "NCPSSD2023001")
        self.assertEqual(best.pdf_url, "https://www.ncpssd.cn/pdf/NCPSSD2023001.pdf")
        self.assertTrue(best.detail_url.startswith("https://www.ncpssd.cn/"))
        self.assertEqual(other.title, "另一个完全不同的题目")
        self.assertEqual(client.last_state.code, cn_sources.STATE_OK)
        self.assertEqual(client.last_state.requests, 1)

    def test_html_response_is_parsed_as_a_fallback(self):
        client = cn_sources.PubScholarClient(http_get=_FakeHttp([(200, PUB_SCHOLAR_HTML)]),
                                             min_interval=0)
        [first, _second] = client.search("人工智能赋能教育评价研究")
        self.assertEqual(first.title, "人工智能赋能教育评价研究")
        self.assertEqual(first.authors, ("李四", "王五"))
        self.assertEqual(first.year, 2024)
        self.assertEqual(first.pubscholar_id, "PS2024A1")
        self.assertEqual(first.pdf_url, "https://www.pubscholar.cn/files/PS2024A1.pdf")
        self.assertEqual(client.last_state.code, cn_sources.STATE_OK)

    def test_a_captcha_page_is_reported_not_solved(self):
        client = self.client([(200, CAPTCHA_PAGE)])
        self.assertEqual(client.search(TITLE), [])
        self.assertEqual(client.last_state.code, cn_sources.STATE_CAPTCHA)
        self.assertIn("不绕过", client.last_state.detail)

    def test_a_login_wall_is_reported_not_bypassed(self):
        client = self.client([(401, LOGIN_PAGE)])
        self.assertEqual(client.search(TITLE), [])
        self.assertEqual(client.last_state.code, cn_sources.STATE_LOGIN)

    def test_forbidden_and_rate_limited_are_structured_failures(self):
        forbidden = self.client([(403, "forbidden")])
        self.assertEqual(forbidden.search(TITLE), [])
        self.assertEqual(forbidden.last_state.code, cn_sources.STATE_HTTP_ERROR)
        self.assertEqual(forbidden.last_state.http_status, 403)

        limited = self.client([(429, "slow down")])
        self.assertEqual(limited.search(TITLE), [])
        self.assertEqual(limited.last_state.code, cn_sources.STATE_RATE_LIMITED)

    def test_a_non_chinese_title_never_touches_the_network(self):
        http = _FakeHttp([(200, NCPSSD_JSON)])
        client = cn_sources.NcpssdClient(http_get=http, min_interval=0)
        self.assertEqual(client.search("Deep learning in nature"), [])
        self.assertEqual(http.calls, [], "非中文题名一个请求都不该发")
        self.assertEqual(client.last_state.code, cn_sources.STATE_SKIPPED)

    def test_a_pdf_link_on_a_foreign_domain_is_dropped(self):
        payload = json.dumps({"data": {"list": [
            {"title": TITLE, "author": AUTHOR, "year": "2023",
             "pdfUrl": "https://onlinelibrary.wiley.com/doi/pdf/10.1/x"}]}},
            ensure_ascii=False)
        client = self.client([(200, payload)])
        [row] = client.search(TITLE)
        self.assertEqual(row.pdf_url, "", "第三方付费墙的 PDF 链接绝不能被当成开放全文")


class PubScholarClientTests(unittest.TestCase):
    def test_search_url_carries_the_query_not_credentials(self):
        url = cn_sources.PubScholarClient().build_search_url("深度学习")
        self.assertIn("www.pubscholar.cn/search", url)
        self.assertIn("%E6%B7%B1%E5%BA%A6%E5%AD%A6%E4%B9%A0", url)
        self.assertNotIn("token", url.casefold())

    def test_transport_failure_degrades_to_a_status(self):
        client = cn_sources.PubScholarClient(http_get=lambda *_a, **_k: (None, b"", "URLError"),
                                             min_interval=0)
        self.assertEqual(client.search("深度学习"), [])
        self.assertEqual(client.last_state.code, cn_sources.STATE_TRANSPORT_ERROR)


# --------------------------------------------------------------------------- #
# 2. 补全闸门（ADR-0002：只补空位）
# --------------------------------------------------------------------------- #
def review_record(**fields) -> BibRecord:
    base = {"title": TITLE, "first_author_family": AUTHOR, "year": YEAR,
            "confirmation_status": "review", "tier": "C", "source": "gb7714",
            "language": "zh"}
    base.update(fields)
    return BibRecord(**base)


class EnrichCnRecordTests(unittest.TestCase):
    def test_a_high_confidence_hit_is_confirmed_and_fills_the_blanks(self):
        client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, authors=(AUTHOR,),
                                      year=YEAR, journal=JOURNAL, volume="45",
                                      issue="3", pages="12-25", ncpssd_id="N1",
                                      detail_url="https://www.ncpssd.cn/Literature/article/N1")])
        enriched, candidates, note = cn_sources.enrich_cn_record(review_record(),
                                                                 clients=[client])
        self.assertEqual(enriched.confirmation_status, "confirmed")
        self.assertEqual(enriched.decided_by, "auto")
        self.assertEqual(enriched.tier, "A")
        self.assertEqual(dict(enriched.external_ids), {"ncpssd": "N1"})
        self.assertEqual(enriched.work_key, "ncpssd:N1", "身份从 fp: 变成平台键")
        self.assertEqual(enriched.journal, JOURNAL)
        self.assertEqual(enriched.issue, "3")
        self.assertTrue(enriched.source_url.startswith("https://www.ncpssd.cn/"))
        self.assertIn("自动确认", note)
        self.assertEqual(len(candidates), 1)

    def test_existing_values_are_never_overwritten(self):
        original = review_record(journal="原刊名", volume="99", pages="1-2", year=YEAR,
                                 doi="10.1234/keep")
        client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, authors=(AUTHOR,),
                                      year=YEAR, journal="新刊名", volume="45",
                                      pages="12-25", ncpssd_id="N1")])
        enriched, _candidates, _note = cn_sources.enrich_cn_record(original, clients=[client])
        self.assertEqual(enriched.journal, "原刊名")
        self.assertEqual(enriched.volume, "99")
        self.assertEqual(enriched.pages, "1-2")
        self.assertEqual(enriched.doi, "10.1234/keep", "原有 DOI 一个字都不许动")
        self.assertEqual(enriched.issue, "", "候选里没有期号就不该凭空生成")

    def test_a_single_character_surname_never_auto_confirms(self):
        self.assertEqual(extract_cn_first_author("张"), "")
        client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, authors=("张",),
                                      year=YEAR, ncpssd_id="N1")])
        enriched, candidates, note = cn_sources.enrich_cn_record(
            review_record(first_author_family="张"), clients=[client])
        self.assertEqual(enriched.confirmation_status, "review", "单字姓绝不放行")
        self.assertTrue(candidates)
        self.assertIn("未达自动确认门槛", note)

    def test_a_medium_confidence_hit_stays_in_review_with_candidates(self):
        nearly = TITLE[:-1] + "初探"          # 相似度高于 0.72，但明显不是同一篇的字面
        client = _FakeClient(hits=[hit(source="ncpssd", title=nearly, authors=(AUTHOR,),
                                      year=YEAR, ncpssd_id="N2")])
        enriched, candidates, note = cn_sources.enrich_cn_record(review_record(),
                                                                 clients=[client])
        self.assertEqual(enriched.confirmation_status, "review")
        self.assertEqual(enriched.external_ids, (), "没确认就不许写平台标识")
        self.assertGreaterEqual(len(candidates), 1)
        self.assertLessEqual(len(candidates), cn_sources.MAX_CANDIDATES)
        self.assertIn("similarity", candidates[0])

    def test_a_year_mismatch_blocks_the_auto_confirm(self):
        client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, authors=(AUTHOR,),
                                      year=YEAR - 4, ncpssd_id="N1")])
        enriched, _candidates, _note = cn_sources.enrich_cn_record(review_record(),
                                                                   clients=[client])
        self.assertEqual(enriched.confirmation_status, "review")

    def test_offline_and_english_titles_send_nothing(self):
        client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, year=YEAR)])
        cn_sources.enrich_cn_record(review_record(), clients=[client], offline=True)
        self.assertEqual(client.calls, [], "离线模式一个请求都不发")
        english = BibRecord(title="Deep learning in nature", confirmation_status="review")
        cn_sources.enrich_cn_record(english, clients=[client])
        self.assertEqual(client.calls, [], "纯英文引文不进中文源")

    def test_a_confirmed_record_with_a_doi_is_left_alone(self):
        confirmed = BibRecord(doi="10.1234/x", title=TITLE, confirmation_status="confirmed")
        client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, year=YEAR)])
        enriched, candidates, note = cn_sources.enrich_cn_record(confirmed, clients=[client])
        self.assertIs(enriched, confirmed)
        self.assertEqual(candidates, [])
        self.assertEqual(client.calls, [])


# --------------------------------------------------------------------------- #
# 3. Stage-1：GB/T 7714 中文引文 → 补全 → 确认
# --------------------------------------------------------------------------- #
class StageOneEnrichTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)

    def _citation_file(self) -> Path:
        path = Path(self._tmp.name) / "gb.txt"
        path.write_text("[1] %s. %s[J]. %s, %d, 45(3): 12-25.\n"
                        % (AUTHOR, TITLE, JOURNAL, YEAR), encoding="utf-8")
        return path

    def test_a_bare_gbt_citation_is_enriched_into_a_confirmed_record(self):
        client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, authors=(AUTHOR,),
                                      year=YEAR, journal=JOURNAL, ncpssd_id="N9")])
        result = run_discovery(self._citation_file(), paths=self.paths,
                               offline=False, cn_clients=[client], use_grobid=False)
        [parsed] = result.records
        self.assertEqual(parsed.title, TITLE)
        self.assertEqual(parsed.confirmation_status, "confirmed")
        self.assertEqual(parsed.decided_by, "auto")
        self.assertEqual(dict(parsed.external_ids), {"ncpssd": "N9"})
        self.assertEqual(parsed.item_key, "ncpssd:N9")
        self.assertEqual(len(client.calls), 1, "一条引文只查一次")

    def test_offline_discovery_makes_no_request_at_all(self):
        client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, year=YEAR)])
        result = run_discovery(self._citation_file(), paths=self.paths,
                               offline=True, cn_clients=[client], use_grobid=False)
        [parsed] = result.records
        self.assertEqual(parsed.confirmation_status, "review")
        self.assertEqual(client.calls, [], "离线发现零外网请求")


# --------------------------------------------------------------------------- #
# 4. Stage-2：中文 L1 适配器
# --------------------------------------------------------------------------- #
def thesis_pages() -> list:
    """中文硕士论文的封面页 + 正文页（身份闸门要的就是这些字）。"""
    return [
        "\n".join([INSTITUTION, "硕士学位论文", TITLE, AUTHOR, str(YEAR)]),
        "\n".join(["第一章 绪论", "本文讨论深度学习在教学设计中的应用路径。", "第 45 卷第 3 期"]),
    ]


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
    name = "fake-cn"

    def __init__(self, pages):
        self.pages = list(pages)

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
        return {}

    def close(self, _doc):
        pass


class _PdfServer:
    """本地假 PDF 服务：给 StreamDownloader 一个真实的 HTTP 响应。"""

    def __init__(self, body: bytes):
        self.body = body
        self.hits = 0
        server = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_GET(self):
                server.hits += 1
                self.send_response(200)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(server.body)))
                self.end_headers()
                self.wfile.write(server.body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)
        return False

    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return "http://%s:%d/paper.pdf" % (host, port)


class _CountingCnAdapter(cn_oa.NcpssdAdapter):
    """把白名单指向本地假服务的中文适配器（生产代码里没有这条分支）。"""

    def __init__(self, client=None):
        super().__init__(transport=None, client=client)
        self.allowed_hosts = ("127.0.0.1",)


def english_target():
    return SimpleNamespace(title="Chromatin assembly in dividing cells",
                           first_author_family="Smith", year=2020,
                           doi="10.1038/nature14539")


class CnStageTwoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "Portable Root"
        self.root.mkdir()
        self.paths = init_portable_root(self.root)
        self.library_dir = base / "lib-cn"
        self.library_dir.mkdir()
        self.db = Database(self.root)
        self.addCleanup(self.db.close)
        self.db.register_library("lib-cn", "中文库", str(self.library_dir))

    # -- 守卫 -------------------------------------------------------------- #
    def test_an_english_target_makes_zero_requests(self):
        transport = _CountingTransport()
        for adapter in (cn_oa.NcpssdAdapter(transport),
                        cn_oa.PubScholarAdapter(transport)):
            result = adapter.query(english_target())
            self.assertEqual(result.code, "SKIPPED_NOT_CHINESE")
            self.assertTrue(result.skipped)
            self.assertEqual(result.candidates, [])
        self.assertEqual(transport.calls, [], "英文目标必须零请求")

    def test_the_chain_skips_them_instantly_for_an_english_doi(self):
        transport = _CountingTransport()
        chain = SourceChain([cn_oa.NcpssdAdapter(transport),
                             cn_oa.PubScholarAdapter(transport),
                             LastResortShadowAdapter()],
                            PortableConfig(), sleep=lambda _s: None, min_interval_seconds=0)
        candidates, trail = chain.collect_candidates("10.1038/nature14539")
        self.assertEqual(candidates, [])
        self.assertEqual(transport.calls, [], "链上也不能碰中文源")
        codes = {row["source"]: row["code"] for row in trail}
        self.assertEqual(codes["ncpssd"], "SKIPPED_NOT_CHINESE")
        self.assertEqual(codes["pubscholar"], "SKIPPED_NOT_CHINESE")
        self.assertEqual(codes["scihub"], "SKIPPED_DISABLED", "影子库默认关闭")

        # 开关打开也只是"允许尝试"：L1 没穷尽时它仍然一个请求都不发。
        enabled_l2 = SourceChain([cn_oa.NcpssdAdapter(transport),
                                  LastResortShadowAdapter(enabled=True, transport=transport)],
                                 PortableConfig(), sleep=lambda _s: None,
                                 min_interval_seconds=0)
        _rows, trail2 = enabled_l2.collect_candidates("10.1038/nature14539")
        codes2 = {row["source"]: row["code"] for row in trail2}
        self.assertEqual(codes2["scihub"], "DEFERRED_UNTIL_L1_EXHAUSTED")
        self.assertEqual(transport.calls, [], "L1 未穷尽时 L2 也不许碰网络")

    def test_both_adapters_are_l1_and_the_shadow_library_stays_last(self):
        chain = reg.build_source_chain(self.paths, PortableConfig())
        names = [adapter.name for adapter in chain.order]
        self.assertIn("ncpssd", names)
        self.assertIn("pubscholar", names)
        # L2 是"整组"排在链尾，不是"某个特定名字排在链尾"：Wave 39A 之后这一组
        # 有三个源（scihub / libgen / annas_archive），链尾是哪一个由 last_resort_order
        # 决定，真正的契约是"任何一个 L2 都不许排到 L1 前面"。
        self.assertIn(names[-1], LAST_RESORT_SOURCES, "L2 恒排链尾")
        for name in names[:-len(LAST_RESORT_SOURCES)] or names:
            self.assertNotIn(name, LAST_RESORT_SOURCES,
                             "L1 之前不许出现任何 L2 源")
        self.assertLess(names.index("ncpssd"), names.index("scihub"))
        self.assertFalse(next(a for a in chain.order if a.name == "scihub").enabled,
                         "影子库默认关闭")
        self.assertNotIn("ncpssd", cn_oa.CN_SOURCE_NAMES[1:])
        ncpssd = next(a for a in chain.order if a.name == "ncpssd")
        self.assertEqual(getattr(ncpssd, "tier", ""), "L1")
        self.assertFalse(getattr(ncpssd, "last_resort", False))
        self.assertIn("ncpssd", builtin_sources.BUILTIN_NAMES)

    # -- 成功路径 ---------------------------------------------------------- #
    def _run(self, chain, backend, records) -> object:
        return execute_bib_records(self.db, self.paths, PortableConfig(), "lib-cn",
                                   records, source_chain=chain, validator_backend=backend,
                                   allow_network=True)

    def test_a_doi_less_thesis_is_downloaded_and_archived_by_pinyin(self):
        record = BibRecord(title=TITLE, first_author_family=AUTHOR, year=YEAR,
                           confirmation_status="confirmed", decided_by="auto", tier="A",
                           doc_type="THESIS", degree="硕士", institution=INSTITUTION,
                           language="zh")
        with _PdfServer(b"%PDF-1.7\n% fake payload\n") as server:
            client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, authors=(AUTHOR,),
                                           year=YEAR, journal=JOURNAL, ncpssd_id="N1",
                                           pdf_url=server.url)])
            chain = SourceChain([_CountingCnAdapter(client)], PortableConfig(),
                                sleep=lambda _s: None, min_interval_seconds=0)
            result = self._run(chain, _FakeBackend(thesis_pages()), [record])
            self.assertEqual(result.counts["archived_new"], 1, result.items)
            self.assertEqual(server.hits, 1, "只该下载一次")
        [entry] = result.items
        self.assertEqual(entry["status"], "archived_new")
        self.assertTrue(entry["rel_path"].startswith("Zh/"), entry["rel_path"])
        self.assertTrue((self.library_dir / entry["rel_path"]).is_file())
        work = self.db._conn.execute(
            "SELECT doi, title FROM works").fetchone()
        self.assertIsNone(work["doi"])
        self.assertEqual(work["title"], TITLE)
        row = self.db._conn.execute(
            "SELECT doi_key, state FROM job_items").fetchone()
        self.assertEqual(row["doi_key"], record.item_key)

    def test_a_thesis_without_any_open_fulltext_fails_cleanly(self):
        record = BibRecord(title=TITLE, first_author_family=AUTHOR, year=YEAR,
                           confirmation_status="confirmed", tier="A", doc_type="THESIS",
                           institution=INSTITUTION, language="zh")
        client = _FakeClient(name="pubscholar", hits=[])
        chain = SourceChain([_CountingCnAdapter(client)], PortableConfig(),
                            sleep=lambda _s: None, min_interval_seconds=0)
        result = self._run(chain, _FakeBackend(thesis_pages()), [record])
        self.assertEqual(result.counts["failed"], 1, result.items)
        [entry] = result.items
        self.assertEqual(entry["error_code"], "E_NO_DOI_SOURCE")

        job_id = int(self.db.get_latest_job_id())
        manifest_path = Path(self._tmp.name) / "unresolved.json"
        export_unresolved_manifest(self.db, job_id, manifest_path)
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        [item] = payload["items"]
        self.assertEqual(item["title"], TITLE)
        self.assertEqual(item["work_key"], record.item_key)
        self.assertEqual(item["doc_type"], "THESIS")
        self.assertEqual(item["institution"], INSTITUTION)

    def test_a_captcha_wall_leaves_a_record_and_never_bypasses(self):
        record = BibRecord(title=TITLE, first_author_family=AUTHOR, year=YEAR,
                           confirmation_status="confirmed", tier="A", language="zh")
        client = _FakeClient(hits=[], code="CAPTCHA_REQUIRED", detail="命中人机验证页")
        chain = SourceChain([_CountingCnAdapter(client)], PortableConfig(),
                            sleep=lambda _s: None, min_interval_seconds=0)
        result = self._run(chain, _FakeBackend(thesis_pages()), [record])
        [entry] = result.items
        self.assertEqual(entry["status"], "failed")
        self.assertEqual(entry["error_code"], "CAPTCHA_REQUIRED",
                         "命中验证码必须原样带出，绝不降级成'下载失败'")
        item_id = self.db._conn.execute(
            "SELECT id FROM job_items").fetchone()["id"]
        rows = self.db._conn.execute(
            "SELECT source, error_type FROM source_attempts WHERE job_item_id = ?",
            (item_id,)).fetchall()
        self.assertIn(("ncpssd", "CAPTCHA_REQUIRED"),
                      [(row["source"], row["error_type"]) for row in rows])

    def test_a_title_only_record_is_still_refused_by_the_queue_gate(self):
        # 入队闸门在 ``pipeline_manager`` 一侧（Wave 35A 已钉死 ``E_BAD_RECORDS``）。
        # 这里只确认同一条判定没有被中文源的接入悄悄放开——否则一个光秃秃的标题
        # 会被送去查公益站点，既查不到也认不回。
        record = BibRecord(title="只有标题", confirmation_status="confirmed", tier="C")
        self.assertFalse(record.is_queueable)


# --------------------------------------------------------------------------- #
# 5. 名单与契约（内置源注册、白名单、清单）
# --------------------------------------------------------------------------- #
class RegistryContractTests(unittest.TestCase):
    def test_the_two_chinese_sources_are_builtin_plugin_modules(self):
        for name in ("ncpssd", "pubscholar"):
            spec = builtin_sources.spec_for(name)
            self.assertIsNotNone(spec, name)
            manifest = builtin_sources.manifest_for(name)
            self.assertEqual(manifest["api_version"], 1)
            self.assertEqual(manifest["name"], name)
            self.assertEqual(manifest["required_env"], [], "公益源不该要任何密钥")
            adapter = spec["module"].create_source(SimpleNamespace(transport=None))
            self.assertTrue(callable(getattr(adapter, "fetch", None)))
            self.assertTrue(callable(getattr(adapter, "query", None)))

    def test_candidates_are_only_ever_pdf_urls_on_allowed_hosts(self):
        client = _FakeClient(hits=[hit(source="ncpssd", title=TITLE, authors=(AUTHOR,),
                                       year=YEAR, pdf_url="https://evil.example/x.pdf"),
                                   hit(source="ncpssd", title=TITLE, authors=(AUTHOR,),
                                       year=YEAR, pdf_url="https://www.ncpssd.cn/a.pdf")])
        adapter = cn_oa.NcpssdAdapter(client=client)
        result = adapter.query(SimpleNamespace(title=TITLE, first_author_family=AUTHOR,
                                               year=YEAR))
        self.assertEqual(result.code, "CANDIDATES")
        self.assertEqual([c.url for c in result.candidates],
                         ["https://www.ncpssd.cn/a.pdf"],
                         "白名单域之外的链接一律丢弃")

    def test_a_low_similarity_hit_is_not_offered_for_download(self):
        client = _FakeClient(hits=[hit(source="ncpssd", title="完全不同的一个题目名称",
                                       authors=(AUTHOR,), year=YEAR,
                                       pdf_url="https://www.ncpssd.cn/b.pdf")])
        adapter = cn_oa.NcpssdAdapter(client=client)
        result = adapter.query(SimpleNamespace(title=TITLE, first_author_family=AUTHOR,
                                               year=YEAR))
        self.assertEqual(result.code, "NO_CANDIDATE")

    def test_cn_author_hit_is_the_same_helper_the_gate_uses(self):
        self.assertTrue(cn_author_hit(AUTHOR, "张  三"))
        self.assertFalse(cn_author_hit("张", "张老师"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
