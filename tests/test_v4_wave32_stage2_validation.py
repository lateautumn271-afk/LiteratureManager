"""Wave 32A：Stage-2 校验与临时槽位的五个真实根因（Job #4 复盘）。

五组覆盖：

1. **Crossref ``editor`` 兜底**：编著书在 Crossref 里没有 ``author``，编者落在
   ``editor``；只读 ``author`` 会让 ``first_author_family`` 变 None，508 页的完整
   书籍被误判成 ``INSUFFICIENT_EVIDENCE``。同时校验 ``record.journal/volume/pages``
   真的被透传进 ``WorkTarget``。
2. **书籍前导页采样 + 书籍预览守卫**：多页文档（``pages >= 10``）前两页缺版权信号
   时补采第 3–6 页；版权法页给出的年份必须能进 ``text_sample``。MIT Press 的
   78 页预览每页页脚都带 ``bookpreview-pdf``，正文远超 4000 字符——``BOOK_PREVIEW``
   **不受** ``SUSPICIOUS_TEXT_LIMIT`` 约束，但仍不许误伤正文里讨论 "book preview"
   的普通论文。
3. **OCR 缺年份时的严格复合证据**：``title + author + journal + (volume|pages)``
   四项独立证据可放行；缺期刊/卷页仍必须是 ``INSUFFICIENT_EVIDENCE``；DOI 冲突
   优先级不动（6 页书评 ``10.26570/isad.1235854`` 那种误判必须继续被拦住）。
4. **Sci-Hub ``?download=true`` 去重**：同一份 PDF 的两个入口只留一条候选，且留
   干净的那条——否则第一条校验失败后第二条会再下一遍。
5. **不再对已 release 的 ``.part`` 发 ``Range``**：换候选必须换槽位，``HTTP 416``
   不再出现，留给人工复核的 ``.part`` 一个字节都不许动；同候选续传照旧工作。

全部离线：HTTP 只连测试自己起的 ``127.0.0.1`` 服务；PDF 用假后端，不碰真 PyMuPDF。
"""

import hashlib
import http.server
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SOURCE = Path(__file__).resolve().parents[1]
if str(SOURCE / "src") not in sys.path:
    sys.path.insert(0, str(SOURCE / "src"))

from litman.acquisition import shadow_scihub as shadow  # noqa: E402
from litman.acquisition.downloader import StreamDownloader  # noqa: E402
from litman.acquisition.temp_workspace import (  # noqa: E402
    TempWorkspace,
    slot_key,
)
from litman.portable import PortableConfig, init_portable_root  # noqa: E402
from litman.pipeline import metadata as metadata_mod  # noqa: E402
from litman.pipeline import orchestrator  # noqa: E402
from litman.validation import gate, identity, pdf_tech  # noqa: E402


# --------------------------------------------------------------------------- #
# 假 PDF 后端（只实现 validate_pdf_technical 用到的协议）
# --------------------------------------------------------------------------- #
class _Pixmap:
    width = 64
    height = 64
    samples = b"\x10" * (64 * 64)          # 有墨迹，避免被判空白页


class _FakeDoc:
    def __init__(self, pages):
        self.pages = pages

    def close(self):
        pass


class _FakeBackend:
    name = "fake"

    def __init__(self, pages):
        self.pages = pages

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
        return {"title": "Wave 32A sampling fixture"}

    def close(self, _doc):
        pass


def _run_tech(pages):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "sample.pdf"
        path.write_bytes(b"%PDF-1.7\n% fake payload\n")
        return pdf_tech.validate_pdf_technical(path, backend=_FakeBackend(pages))


# --------------------------------------------------------------------------- #
# 1. Crossref editor 兜底 + WorkTarget 书目字段透传
# --------------------------------------------------------------------------- #
class EditorFallbackTests(unittest.TestCase):
    """编著书（edited volume）没有 author，只有 editor。"""

    EDITED_VOLUME = {
        "message": {
            "title": ["The Blackwell Companion to Major Social Theorists"],
            # 编著书在 Crossref 里就是这样：author 缺失，editor 齐全。
            "editor": [
                {"family": "Ritzer", "given": "George"},
                {"family": "Stepnisky", "given": "Jeffrey"},
            ],
            "container-title": ["Wiley Blackwell Companions to Sociology"],
            "published-print": {"date-parts": [[2011]]},
            "volume": "1",
            "page": "1-640",
            "type": "book",
        }
    }

    def _metadata(self, payload):
        with mock.patch.object(orchestrator, "_http_json", return_value=payload):
            return orchestrator._metadata_from_crossref("10.1002/9781119023913")

    def test_editor_becomes_the_first_author_family(self):
        metadata = self._metadata(self.EDITED_VOLUME)
        self.assertEqual(metadata["authors"], ["George Ritzer", "Jeffrey Stepnisky"])
        self.assertEqual(metadata["first_author_family"], "Ritzer",
                         "编著书必须用编者当第一作者，否则整本书被判成无作者")
        self.assertEqual(metadata["author_source"], "editor")

    def test_author_wins_when_both_lists_exist(self):
        payload = {"message": {
            "title": ["A real article"],
            "author": [{"family": "Doe", "given": "Jane"}],
            "editor": [{"family": "Ritzer", "given": "George"}],
        }}
        metadata = self._metadata(payload)
        self.assertEqual(metadata["authors"], ["Jane Doe"])
        self.assertEqual(metadata["author_source"], "author",
                         "有 author 时绝不能拿 editor 顶替")

    def test_neither_list_stays_empty(self):
        metadata = self._metadata({"message": {"title": ["Anonymous report"]}})
        self.assertEqual(metadata["authors"], [])
        self.assertIsNone(metadata["first_author_family"])
        self.assertEqual(metadata["author_source"], "")


class WorkTargetFieldForwardingTests(unittest.TestCase):
    """期刊 / 卷 / 页码必须从 BibRecord 透传进 WorkTarget。"""

    @staticmethod
    def _record(**overrides):
        base = dict(
            doi="10.3102/00028312031003453",
            title="The Progress of Educational Research in a Changing World",
            authors=("Doe, Jane",),
            first_author_family=None,
            year=1994,
            kind="ARTICLE",
            isbn="", edition="", journal="", volume="", pages="",
            decided_by="", source="", tier="", confirmation_status="",
            raw_citation="",
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def test_journal_volume_pages_reach_the_target(self):
        target, bib = metadata_mod.resolve_work_target(self._record(
            journal="American Educational Research Journal",
            volume="31", pages="453-479"))
        self.assertEqual(target.journal, "American Educational Research Journal")
        self.assertEqual(target.volume, "31")
        self.assertEqual(target.pages, "453-479")
        self.assertEqual(bib["journal"], "American Educational Research Journal",
                         "bib_payload 仍要原样带过去（可追溯）")

    def test_missing_fields_stay_none(self):
        target, _bib = metadata_mod.resolve_work_target(self._record())
        self.assertIsNone(target.journal)
        self.assertIsNone(target.volume)
        self.assertIsNone(target.pages)


# --------------------------------------------------------------------------- #
# 2a. 书籍前导页采样
# --------------------------------------------------------------------------- #
COPYRIGHT_PAGE = (
    "Copyright (c) 2014 John Wiley & Sons, Ltd\n"
    "Registered Office: John Wiley & Sons Ltd, The Atrium, Southern Gate\n"
    "ISBN 978-1-119-02391-3 (hardback)\n"
    "A catalogue record for this book is available from the British Library.\n"
)


def _book_pages(total=12, copyright_index=4):
    """半标题页 + 丛书页 + 正文……版权法页在第 5 页（索引 4）。"""
    pages = ["The Blackwell Companion\n\n(blank verso)\n"]
    pages.append("Wiley Blackwell Companions to Sociology\nSeries Editor: George Ritzer\n")
    for index in range(2, total):
        if index == copyright_index:
            pages.append(COPYRIGHT_PAGE)
        elif index == total - 1:
            pages.append("References\n1. Smith J. (2011) doi:10.9999/cited.only.2011\n")
        else:
            pages.append("Chapter body page %d\n%s" % (index + 1, "text " * 120))
    return pages


class FrontMatterSamplingTests(unittest.TestCase):
    def test_copyright_year_on_page_five_reaches_the_sample(self):
        result = _run_tech(_book_pages())
        self.assertIn("2014", result.text_sample, "版权法页的年份必须救回来")
        self.assertIn("ISBN 978-1-119-02391-3", result.text_sample)
        self.assertNotIn("10.9999/cited.only.2011", result.text_sample,
                         "补采前导页绝不代表可以碰末页参考文献")
        self.assertLessEqual(len(result.text_sample), pdf_tech.TEXT_SAMPLE_LIMIT)

    def test_short_documents_never_look_past_page_two(self):
        result = _run_tech(_book_pages(total=6))
        self.assertNotIn("2014", result.text_sample,
                         "少于 10 页的文档前两页就是全文，没有'版权页在第 5 页'这回事")

    def test_existing_copyright_signal_stops_the_extra_pages(self):
        pages = _book_pages()
        pages[0] = "The Blackwell Companion\nAll rights reserved.\n"
        result = _run_tech(pages)
        self.assertNotIn("ISBN 978-1-119-02391-3", result.text_sample,
                         "前两页已经有版权信号，就不该再翻页")

    def test_front_matter_budget_is_bounded(self):
        pages = ["Half title\n", "Series page\n"]
        for index in range(2, 12):
            pages.append("Front matter page %d\n%s" % (index + 1, "z" * 4000))
        result = _run_tech(pages)
        self.assertLessEqual(len(result.text_sample), pdf_tech.TEXT_SAMPLE_LIMIT)
        self.assertLessEqual(
            sum(1 for _ in result.text_sample.split("\n")),
            4000, "补采必须按页预算切碎，不能整页吞进来")


# --------------------------------------------------------------------------- #
# 2b. 书籍预览守卫
# --------------------------------------------------------------------------- #
MIT_FOOTER = ("Downloaded from http://direct.mit.edu/books/monograph/5138/"
              "bookpreview-pdf/2249878 by guest on 12 March 2024")


def _preview_pages(total=78):
    body = []
    for index in range(total):
        text = ("Chapter %d: teaching machines and programmed instruction\n" % (index + 1)
                + "The history of educational technology is long and contested. " * 6
                + "\n" + MIT_FOOTER)
        body.append(text)
    return body


class BookPreviewGuardTests(unittest.TestCase):
    def test_mit_preview_is_suspicious_even_with_plenty_of_text(self):
        pages = _preview_pages()
        joined = "\n".join(pages)
        self.assertGreater(len(joined), pdf_tech.SUSPICIOUS_TEXT_LIMIT,
                           "本用例必须站在'正文够长'的那一边，否则守不住 78 页预览")
        result = _run_tech(pages)
        self.assertEqual(result.status, "SUSPICIOUS_CONTENT")
        self.assertIn("BOOK_PREVIEW", result.anomalies)
        self.assertTrue(result.has_text_layer, "预览有文本层，问题不在文本量")

    def test_preview_never_becomes_verified_through_the_gate(self):
        tech = pdf_tech.TechResult(status="SUSPICIOUS_CONTENT",
                                   anomalies=["BOOK_PREVIEW"], has_text_layer=True)
        passed, decision = gate._decide(tech, identity.IdentityResult("MATCHED_BY_DOI"))
        self.assertFalse(passed)
        self.assertEqual(decision, "NEED_REVIEW")

    def test_prose_about_book_previews_is_not_a_watermark(self):
        pages = ["A review of preview practices in scholarly publishing\n"]
        for index in range(1, 12):
            pages.append("This book preview policy discussion continues on page %d. "
                         "The book preview we examined was shorter than the full work. "
                         % (index + 1) + "analysis " * 80)
        result = _run_tech(pages)
        self.assertNotIn("BOOK_PREVIEW", result.anomalies,
                         "只在正文里讨论 'book preview' 的论文不许误伤")
        self.assertEqual(result.status, "OK")

    def test_every_preview_pattern_is_required(self):
        for sample in ("http://direct.mit.edu/books/monograph/5138/bookpreview-pdf/2249878",
                       "https://www.example.org/bookpreview/1234",
                       "https://cdn.example.org/files/bookpreview.pdf"):
            self.assertTrue(pdf_tech.BOOK_PREVIEW_MARKERS.search(sample), sample)
        for sample in ("book preview", "the preview of the book", "bookreview-pdf"):
            self.assertFalse(pdf_tech.BOOK_PREVIEW_MARKERS.search(sample), sample)

    def test_validator_version_moved_so_cached_verdicts_are_recomputed(self):
        self.assertEqual(pdf_tech.VALIDATOR_VERSION, "lm-pdf-val/1.1",
                         "判定逻辑变了，缓存键必须跟着变，否则旧的 OK 会被复用")


# --------------------------------------------------------------------------- #
# 3. OCR 缺年份时的严格复合证据
# --------------------------------------------------------------------------- #
TITLE = "The Progress of Educational Research in a Changing World"
JOURNAL = "American Educational Research Journal"


def _ocr_footer(year=None):
    parts = ["%s" % JOURNAL, "Fall, Vol. 31, No. 3"]
    if year:
        parts.append(str(year))
    parts.append("pp. 453-479")
    return "\n".join(parts)


def _sample_without_year():
    return "\n".join([
        TITLE,
        "Jane Doe",
        "University of Somewhere",
        _ocr_footer(),
        "Abstract: this paper reviews a decade of curriculum reform. " * 8,
    ])


class CompositeFieldsEvidenceTests(unittest.TestCase):
    def _target(self, **overrides):
        payload = dict(doi="10.3102/00028312031003453", title=TITLE,
                       first_author_family="Doe", year=1994, kind="ARTICLE",
                       journal=JOURNAL, volume="31", pages="453-479")
        payload.update(overrides)
        return identity.WorkTarget(**payload)

    def test_missing_ocr_year_is_rescued_by_independent_fields(self):
        result = identity.classify_identity({}, _sample_without_year(), self._target())
        self.assertEqual(result.method, "MATCHED_BY_COMPOSITE_EVIDENCE")
        self.assertEqual(result.evidence["reason"], "composite_fields_evidence")
        self.assertFalse(result.evidence["fields"]["year_found"],
                         "本用例的前提就是 OCR 丢掉了年份")
        self.assertTrue(result.evidence["fields"]["journal_found"])
        self.assertTrue(result.evidence["fields"]["volume_found"])
        self.assertTrue(result.evidence["fields"]["pages_found"])

    def test_without_journal_the_old_behaviour_is_unchanged(self):
        result = identity.classify_identity({}, _sample_without_year(),
                                            self._target(journal=None))
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE")
        self.assertEqual(result.evidence["reason"], "insufficient_fields")

    def test_title_and_author_alone_are_never_enough(self):
        sample = "\n".join([TITLE, "Jane Doe",
                            "Fall, Vol. 31, No. 3, pp. 453-479"])
        result = identity.classify_identity({}, sample,
                                            self._target(journal=None, volume=None,
                                                         pages=None))
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE")

    def test_journal_without_volume_or_pages_is_not_enough(self):
        result = identity.classify_identity({}, _sample_without_year(),
                                            self._target(volume=None, pages=None))
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE")

    def test_a_short_title_does_not_qualify(self):
        short = identity.WorkTarget(
            doi="10.26570/isad.1235854", title="A Book Review", year=2013,
            first_author_family="Doe", kind="BOOK", journal=JOURNAL,
            volume="31", pages="453-479")
        result = identity.classify_identity({}, _sample_without_year(), short)
        self.assertEqual(result.method, "INSUFFICIENT_EVIDENCE",
                         "少于 4 个词的标题不能被这套字段放行")

    def test_doi_conflict_still_outranks_every_new_field(self):
        """6 页书评（10.26570/isad.1235854）式的误判必须继续被拦住。"""
        book_review = "\n".join([
            TITLE, "Jane Doe", _ocr_footer(),
            "Reviewed by someone else. doi:10.26570/isad.1235854",
        ])
        result = identity.classify_identity({}, book_review, self._target())
        self.assertEqual(result.method, "CONFLICT")
        self.assertEqual(result.evidence["reason"], "doi_conflict")

    def test_field_helpers_reject_near_misses(self):
        corpus = _sample_without_year()
        self.assertTrue(identity.journal_hit_in(JOURNAL, corpus))
        self.assertFalse(identity.journal_hit_in("Journal of Nothing At All", corpus))
        self.assertTrue(identity.volume_hit_in("31", corpus))
        self.assertFalse(identity.volume_hit_in("3", "Fall, Vol. 31, pp. 453-479"),
                         "卷号 3 不能在 '31' 里命中（'No. 3' 那处是期号，本用例刻意去掉）")
        self.assertTrue(identity.volume_hit_in("3", "Fall, Vol. 31, No. 3"))
        self.assertTrue(identity.pages_hit_in("453-479", corpus))
        self.assertTrue(identity.pages_hit_in("453\u2013479",
                                              "pages 453\u2013479"), "en dash 也算页码区间")
        self.assertFalse(identity.pages_hit_in("347-369", corpus),
                         "既不是区间也不是起始页，不能算命中")
        self.assertFalse(identity.pages_hit_in("479-453", corpus),
                         "反向区间不能命中")
        self.assertFalse(identity.journal_hit_in(None, corpus))
        self.assertFalse(identity.volume_hit_in("", corpus))


# --------------------------------------------------------------------------- #
# 4. Sci-Hub ?download=true 去重
# --------------------------------------------------------------------------- #
BASE = "https://sci-hub.vg"
PDF_URL = "https://sci.bban.top/pdf/10.2307/2112679.pdf"


class DownloadParamDedupeTests(unittest.TestCase):
    def test_clean_and_download_variants_collapse_to_one_candidate(self):
        html = ('<iframe src="%s" id="pdf"></iframe>'
                '<a href="#" onclick="location.href=\'%s?download=true\'">save</a>'
                % (PDF_URL, PDF_URL))
        rows = shadow.extract_pdf_candidates(html, BASE)
        self.assertEqual(rows, [PDF_URL],
                         "同一份 PDF 的两个入口必须只留一条，且留干净的那条")

    def test_clean_variant_wins_even_when_it_appears_later(self):
        html = ('<a href="#" onclick="location.href=\'%s?download=true\'">save</a>'
                '<iframe src="%s" id="pdf"></iframe>' % (PDF_URL, PDF_URL))
        rows = shadow.extract_pdf_candidates(html, BASE)
        self.assertEqual(rows, [PDF_URL])

    def test_lone_download_variant_is_kept_as_is(self):
        html = '<a href="#" onclick="location.href=\'%s?download=true\'">save</a>' % PDF_URL
        rows = shadow.extract_pdf_candidates(html, BASE)
        self.assertEqual(rows, [PDF_URL + "?download=true"],
                         "没有干净地址可留时，带参数的候选照样要能下载")

    def test_other_query_parameters_are_not_collapsed(self):
        html = ('<iframe src="%s?page=2"></iframe>'
                '<iframe src="%s?page=3"></iframe>' % (PDF_URL, PDF_URL))
        rows = shadow.extract_pdf_candidates(html, BASE)
        self.assertEqual(len(rows), 2, "?page=N 指向不同字节，不能合并")

    def test_download_flag_off_is_not_redundant(self):
        html = ('<iframe src="%s?download=0"></iframe>'
                '<iframe src="%s?download=true"></iframe>' % (PDF_URL, PDF_URL))
        rows = shadow.extract_pdf_candidates(html, BASE)
        self.assertEqual(len(rows), 2, "?download=0 与 ?download=true 语义相反")

    def test_fragment_is_still_stripped(self):
        html = '<iframe src="%s#view=FitH"></iframe>' % PDF_URL
        self.assertEqual(shadow.extract_pdf_candidates(html, BASE), [PDF_URL])


# --------------------------------------------------------------------------- #
# 5. 槽位隔离：绝不 Range 已 release 的 .part
# --------------------------------------------------------------------------- #
def _pdf(tag: bytes, size=6000):
    head = b"%PDF-1.7\n%" + tag + b"\n"
    filler = tag * ((size - len(head)) // len(tag) + 1)
    return head + filler[: size - len(head)]


PDF_ALPHA = _pdf(b"alpha")
PDF_BETA = _pdf(b"beta")
#: 两个候选长度必须一致：只有长度相同，旧实现才会真的撞出 ``HTTP 416``。
PDF_BETA = PDF_BETA[: len(PDF_ALPHA)].ljust(len(PDF_ALPHA), b"z")


class _QuietServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class _RangeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):        # 静默：测试输出里不要 HTTP 日志
        pass

    # -- helpers -----------------------------------------------------------
    def _record(self):
        self.server.requests.append((self.path, dict(self.headers)))

    def _send(self, status, body, extra=None):
        self.send_response(status)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    # -- verbs -------------------------------------------------------------
    def do_GET(self):
        self._record()
        body = self.server.bodies.get(self.path)
        if body is None:
            self._send(404, b"")
            return
        etag = _etag(body)
        total = len(body)
        raw_range = self.headers.get("Range") or ""
        offset = None
        if raw_range.lower().startswith("bytes="):
            try:
                offset = int(raw_range.split("=", 1)[1].split("-")[0])
            except (IndexError, ValueError):
                offset = None
        common = {"Accept-Ranges": "bytes", "ETag": etag}
        if offset is not None:
            if offset >= total:
                # 这正是 Job #4 的 416：Range 起点落在文件末尾之后。
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % total)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            chunk = body[offset:]
            self._send(206, chunk, dict(common, **{
                "Content-Range": "bytes %d-%d/%d" % (offset, total - 1, total)}))
            return
        self._send(200, body, common)


def _etag(body):
    return '"%s"' % hashlib.sha256(body).hexdigest()[:12]


class _FileServer:
    def __init__(self, bodies):
        self.httpd = _QuietServer(("127.0.0.1", 0), _RangeHandler)
        self.httpd.bodies = dict(bodies)
        self.httpd.requests = []
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base(self):
        return "http://127.0.0.1:%d" % self.httpd.server_address[1]

    @property
    def requests(self):
        return self.httpd.requests

    def headers_for(self, path):
        return [headers for requested, headers in self.httpd.requests
                if requested == path]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class _SlotWorkspaceMixin(unittest.TestCase):
    def _make_workspace(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.paths = init_portable_root(Path(self._tmp.name) / "portable")
        config = replace(PortableConfig(), temp_max_bytes=64 * 1024 * 1024,
                         temp_single_file_max_bytes=16 * 1024 * 1024)
        return TempWorkspace(self.paths, config), config


class SlotIsolationTests(_SlotWorkspaceMixin):
    def test_slot_key_is_stable_and_opaque(self):
        first = slot_key("https://example.org/a.pdf?token=SECRET")
        second = slot_key("https://example.org/a.pdf?token=SECRET")
        self.assertEqual(first, second)
        self.assertEqual(len(first), 10)
        self.assertNotIn("SECRET", first, "meta 里只许留指纹，不许留原文")
        self.assertEqual(slot_key(None), "")

    def test_same_url_resumes_the_same_slot(self):
        workspace, _config = self._make_workspace()
        first = workspace.allocate(job_id=1, item_id=2, source="scihub",
                                   url="https://example.org/a.pdf")
        first.path.write_bytes(b"x" * 100)
        first.meta["etag"] = '"v1"'
        first.save_meta()
        second = workspace.allocate(job_id=1, item_id=2, source="scihub",
                                    url="https://example.org/a.pdf")
        self.assertEqual(second.path, first.path, "同候选必须回到同一个槽位续传")
        self.assertEqual(second.meta["etag"], '"v1"')

    def test_a_different_candidate_gets_a_different_slot(self):
        workspace, _config = self._make_workspace()
        first = workspace.allocate(job_id=1, item_id=2, source="scihub",
                                   url="https://example.org/a.pdf")
        first.path.write_bytes(b"a" * 100)
        first.meta["etag"] = '"v1"'
        first.save_meta()
        second = workspace.allocate(job_id=1, item_id=2, source="scihub",
                                    url="https://example.org/b.pdf")
        self.assertNotEqual(second.path, first.path, "换候选必须换槽位")
        self.assertEqual(first.path.read_bytes(), b"a" * 100,
                         "第一个候选的字节一个都不许动")
        self.assertIsNone(second.meta["etag"], "不同候选不能继承别人的 ETag")

    def test_released_slot_is_never_reused_or_deleted(self):
        workspace, _config = self._make_workspace()
        first = workspace.allocate(job_id=1, item_id=2, source="scihub",
                                   url="https://example.org/a.pdf")
        first.path.write_bytes(b"a" * 100)
        workspace.release(first)
        second = workspace.allocate(job_id=1, item_id=2, source="scihub",
                                    url="https://example.org/a.pdf")
        self.assertNotEqual(second.path, first.path,
                            "已 release 的槽位是待人工复核的现场，不能拿来续传")
        self.assertTrue(first.path.exists())
        self.assertEqual(first.path.read_bytes(), b"a" * 100)
        self.assertFalse(first.meta_path.exists() and
                         '"active": true' in first.meta_path.read_text(encoding="utf-8"),
                         "旧槽位的 meta 仍是 active=false")

    def test_legacy_callers_without_url_still_adopt_by_name(self):
        workspace, _config = self._make_workspace()
        first = workspace.allocate(job_id=1, item_id=2, source="openalex")
        first.path.write_bytes(b"x" * 50)
        second = workspace.allocate(job_id=1, item_id=2, source="openalex")
        self.assertEqual(second.path, first.path)


class NoRangeAgainstReleasedPartTests(_SlotWorkspaceMixin):
    def setUp(self):
        self.server = _FileServer({"/a.pdf": PDF_ALPHA, "/b.pdf": PDF_BETA})
        self.addCleanup(self.server.close)
        self.workspace, self.config = self._make_workspace()
        self.downloader = StreamDownloader(self.workspace, None, self.config)
        keepalive = getattr(self.downloader, "_keepalive", None)
        if keepalive is not None and hasattr(keepalive, "close"):
            self.addCleanup(keepalive.close)

    def test_second_candidate_never_sends_a_range_against_the_first_download(self):
        first, _attempts = self.downloader.download_isolated(
            job_id=1, item_id=2, doi="10.2307/2112679",
            url=self.server.base + "/a.pdf", source="scihub", max_attempts=1)
        self.assertTrue(first.ok, first.code)
        self.assertEqual(first.sha256, hashlib.sha256(PDF_ALPHA).hexdigest())
        kept = sorted(self.workspace.root.glob("*.part"))
        self.assertEqual(len(kept), 1)
        snapshot = kept[0].read_bytes()

        second, _attempts = self.downloader.download_isolated(
            job_id=1, item_id=2, doi="10.2307/2112679",
            url=self.server.base + "/b.pdf", source="scihub", max_attempts=1)
        self.assertTrue(second.ok, "换候选必须重新下，而不是对着旧文件发 Range：%s"
                        % second.code)
        self.assertEqual(second.sha256, hashlib.sha256(PDF_BETA).hexdigest())
        for headers in self.server.headers_for("/b.pdf"):
            self.assertNotIn("Range", headers,
                             "第二个候选不许带 Range（起点越过末尾 → HTTP 416）")
        self.assertEqual(kept[0].read_bytes(), snapshot,
                         "复核用的 .part 一个字节都不许动")

    def test_same_candidate_resume_still_works(self):
        url = self.server.base + "/a.pdf"
        slot = self.workspace.allocate(job_id=7, item_id=8, source="scihub", url=url)
        slot.path.write_bytes(PDF_ALPHA[:100])
        slot.meta.update({"etag": _etag(PDF_ALPHA), "active": True})
        slot.save_meta()

        outcome, _attempts = self.downloader.download_isolated(
            job_id=7, item_id=8, doi="10.2307/2112679", url=url,
            source="scihub", max_attempts=1)
        self.assertTrue(outcome.ok, outcome.code)
        self.assertTrue(outcome.resumed, "同候选必须走 206 续传")
        self.assertEqual(outcome.sha256, hashlib.sha256(PDF_ALPHA).hexdigest())
        self.assertTrue(any(headers.get("Range") == "bytes=100-"
                            for headers in self.server.headers_for("/a.pdf")))

    def test_released_part_is_not_ranged_even_with_a_matching_etag(self):
        """最后一道闸：即便调用方硬塞一个已 release 的槽位，也不许发 Range。"""
        url = self.server.base + "/a.pdf"
        slot = self.workspace.allocate(job_id=9, item_id=9, source="scihub", url=url)
        slot.path.write_bytes(PDF_ALPHA)          # 已经是完整文件
        slot.meta.update({"etag": _etag(PDF_ALPHA), "active": True})
        slot.save_meta()
        self.workspace.release(slot)

        self.downloader._attempt(slot, url, doi="10.2307/2112679",
                                 source="scihub")
        for headers in self.server.headers_for("/a.pdf"):
            self.assertNotIn("Range", headers)


if __name__ == "__main__":
    unittest.main()
