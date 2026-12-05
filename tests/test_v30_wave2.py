"""V3.0 Wave 2：DOFE Round 2 精修（多作者 + 作者前缀兜底 + 短标题放行 + 跨页页眉）。

全部离线、零外网、零真实窗口。

1. **多作者保留**：``pdf_grobid._authors`` 丢掉"单字母姓氏"这类脏项（GROBID 把
   名字缩写误读成姓），``doi_pdf_source._build_ref`` 保留前 5 位作者，让下游拿到
   原文作者前缀；首作者姓氏语义不变。
2. **作者前缀兜底**：``DOFE_v6.prefix_author_evidence`` 在 ``author_matches`` 给出
   False/None 时，用"候选第一作者姓氏按词边界出现在原文题名之前"补证；书评
   （``Axten 1973`` 评 ``Newell & Simon 1972``）必须继续被拒。
3. **短标题高证据放行**：两词精准题名（``Certified Grasping``）在 sim≥0.99 +
   同作者 + 同年 + 类型对 + 有出版/注册证据时允许 ``safe_title``；无出版证据的
   短书名照旧进不来。
4. **跨页重复页眉/页脚剥离**：``pdf_refs.strip_repeated_furniture`` 只在 ≥2 页的
   顶部/底部重复、归一化长度 ≤80、且不含 DOI 时才删。
"""

from __future__ import annotations

import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from litman.discovery import DOFE_v6 as dofe  # noqa: E402
from litman.discovery import doi_pdf_source, pdf_grobid, pdf_refs, pdf_text, pdf_title  # noqa: E402
from litman.discovery.bib_record import extract_first_author_family  # noqa: E402
from litman.discovery.pdf_refs import Entry, Line  # noqa: E402

TEI = "http://www.tei-c.org/ns/1.0"


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def _bibl(inner: str) -> ET.Element:
    return ET.fromstring('<bibl xmlns="%s">%s</bibl>' % (TEI, inner))


def _author(surname: str = "", forenames=(), org: str = "") -> str:
    if org:
        return "<author><orgName>%s</orgName></author>" % org
    parts = "".join("<forename>%s</forename>" % name for name in forenames)
    body = ("<surname>%s</surname>" % surname if surname else "") + parts
    return "<author><persName>%s</persName></author>" % body


def _entry(text: str, *, page: int = 1, x0: float = 50.0) -> Entry:
    return Entry(marker="", text=text, page=page, x0=x0)


def _line(text: str, *, page: int = 1, y0: float = 0.0, x0: float = 50.0,
          width: float = 160.0, col: int = 0) -> Line:
    return Line(page=page, block=0, x0=x0, y0=y0, x1=x0 + width, y1=y0 + 14.0,
                size=9.0, text=text, col=col)


# --------------------------------------------------------------------------- #
# 1a. GROBID 作者脏项过滤
# --------------------------------------------------------------------------- #
class GrobidAuthors(unittest.TestCase):
    def test_a_lone_single_letter_surname_is_dropped(self):
        bibl = _bibl("<analytic>%s%s%s</analytic>" % (
            _author("Hargraves", ["Charles", "R"]),
            _author("C"),                      # 脏项：缩写的首字母被当成姓
            _author("Liu", ["C.", "Karen"]),
        ))
        self.assertEqual(pdf_grobid._authors(bibl), ["Hargraves CR", "Liu CK"])

    def test_a_real_forename_rescues_the_truncated_surname(self):
        # "C. Karen Liu" 被读成 surname="C" + forename "Karen" + "Liu"
        bibl = _bibl("<analytic>%s</analytic>" % _author("C", ["Karen", "Liu"]))
        self.assertEqual(pdf_grobid._authors(bibl), ["Liu K"])

    def test_a_two_letter_surname_is_not_treated_as_initials(self):
        # Li 是真姓，绝不能被当成缩写丢掉
        bibl = _bibl("<analytic>%s%s</analytic>" % (
            _author("Li", ["Wei"]), _author("Wu", ["Bo"])))
        self.assertEqual(pdf_grobid._authors(bibl), ["Li W", "Wu B"])

    def test_an_all_caps_real_surname_keeps_its_place(self):
        bibl = _bibl("<analytic>%s</analytic>" % _author("BASS", ["Henry"]))
        self.assertEqual(pdf_grobid._authors(bibl), ["BASS H"])

    def test_an_organisation_author_is_kept(self):
        bibl = _bibl("<analytic>%s%s</analytic>" % (
            _author("Tan", ["Ming"]), _author(org="GTEx Consortium")))
        self.assertEqual(pdf_grobid._authors(bibl), ["Tan M", "GTEx Consortium"])

    def test_a_full_author_list_survives_in_order(self):
        names = [("Hargraves", ["Charles", "R"]), ("McCormick", ["Garth", "P"]),
                 ("Liu", ["C.", "Karen"]), ("Doshi", ["N"]), ("Donlon", ["E"])]
        bibl = _bibl("<analytic>%s</analytic>"
                     % "".join(_author(family, fore) for family, fore in names))
        self.assertEqual(pdf_grobid._authors(bibl),
                         ["Hargraves CR", "McCormick GP", "Liu CK", "Doshi N", "Donlon E"])


# --------------------------------------------------------------------------- #
# 1b. _build_ref 保留前 5 位作者
# --------------------------------------------------------------------------- #
RAW_MULTI = ("C. Karen Liu, N. Doshi, E. Donlon. Certified Grasping for "
             "Underactuated Hands. In: Proc. ICRA, 2019, pp. 1-9.")


def _build(raw: str, authors) -> object:
    fields = {"title": "", "authors": list(authors), "year": 2019,
              "journal": "Proc. ICRA", "volume": "", "pages": "1-9",
              "kind": "conference"}
    return doi_pdf_source._build_ref(dofe, pdf_grobid, pdf_title, 1,
                                     _entry(raw), fields)


class BuildRefAuthors(unittest.TestCase):
    def test_all_authors_are_kept_up_to_five(self):
        built = _build(RAW_MULTI, ["Liu CK", "Doshi N", "Donlon E", "Hogan F",
                                   "McCormick GP", "Hargraves CR"])
        self.assertEqual(built.ref.author,
                         "Liu CK, Doshi N, Donlon E, Hogan F, McCormick GP")

    def test_the_first_author_semantics_are_unchanged(self):
        built = _build(RAW_MULTI, ["Liu CK", "Doshi N", "Donlon E"])
        self.assertEqual(dofe.surname_tokens(built.ref.author), ("liu",))
        self.assertEqual(extract_first_author_family(built.ref.author), "Liu")

    def test_a_single_author_is_left_alone(self):
        built = _build(RAW_MULTI, ["Liu CK"])
        self.assertEqual(built.ref.author, "Liu CK")

    def test_blank_entries_are_dropped(self):
        built = _build(RAW_MULTI, ["Liu CK", "  ", "Doshi N"])
        self.assertEqual(built.ref.author, "Liu CK, Doshi N")

    def test_no_authors_still_yields_an_empty_string(self):
        built = _build(RAW_MULTI, [])
        self.assertEqual(built.ref.author, "")


# --------------------------------------------------------------------------- #
# 1c. 作者前缀兜底匹配
# --------------------------------------------------------------------------- #
RAW_ICRA = ("Charles R Hargraves, Garth P McCormick. Certified Grasping: A Case "
            "for Robotic Grasping. In: Proc. ICRA, 2019, pp. 1-9.")
TITLE_ICRA = "Certified Grasping: A Case for Robotic Grasping"


def _icra_ref(**kwargs):
    base = dict(number="1", raw=RAW_ICRA, title=TITLE_ICRA, author="Charles R",
                year=2019, embedded_dois=[], journal="", volume="", pages="")
    base.update(kwargs)
    return dofe.Reference(**base)


def _icra_candidate(**kwargs) -> dict:
    base = dict(doi="10.1109/icra.2019.8793802", title=TITLE_ICRA,
                authors=["Charles R Hargraves", "Garth P McCormick"],
                year=2019, years=[2019], kind="journal-article", source="crossref")
    base.update(kwargs)
    return base


class AuthorPrefix(unittest.TestCase):
    def test_the_prefix_is_everything_before_the_title(self):
        prefix = dofe.author_prefix(_icra_ref())
        self.assertEqual(prefix.strip(), "Charles R Hargraves, Garth P McCormick.")
        self.assertNotIn("Certified", prefix)

    def test_the_prefix_falls_back_to_the_first_year_or_period(self):
        # 题名被 OCR 改了字，规范化定位失败 → 退回"第一个年份/句号之前"
        ref = _icra_ref(title="Certified Grasping: A Kase for Robotic Grasping",
                        raw="Hargraves CR, McCormick GP. Some other wording 2019.")
        self.assertEqual(dofe.author_prefix(ref).strip(), "Hargraves CR, McCormick GP")

    def test_an_empty_raw_yields_no_prefix(self):
        self.assertEqual(dofe.author_prefix(_icra_ref(raw="")), "")

    def test_the_candidate_family_in_the_prefix_is_evidence(self):
        self.assertTrue(dofe.prefix_author_evidence(_icra_ref(), _icra_candidate()))

    def test_a_given_name_never_counts_as_the_family(self):
        # 前缀里有 "Charles"，但候选首作者的姓是 Xavier：不能拿名字去凑证据
        candidate = _icra_candidate(authors=["Charles R Xavier"])
        self.assertFalse(dofe.prefix_author_evidence(_icra_ref(), candidate))
        self.assertFalse(dofe.assess(_icra_ref(), candidate)["author_prefix_ok"])

    def test_the_match_must_be_a_whole_word(self):
        ref = _icra_ref()
        self.assertFalse(dofe.prefix_author_evidence(
            ref, _icra_candidate(authors=["Hargrave SJ"])))
        self.assertTrue(dofe.prefix_author_evidence(
            ref, _icra_candidate(authors=["Hargraves SJ"])))

    def test_a_two_letter_family_is_not_used_as_evidence(self):
        ref = _icra_ref(raw="Li W. Certified Grasping: A Case for Robotic Grasping. 2019.")
        self.assertFalse(dofe.prefix_author_evidence(ref, _icra_candidate(authors=["Li W"])))

    def test_a_book_review_author_is_never_rescued(self):
        review = dofe.Reference(
            number="3",
            raw="Axten S. Review of Human Problem Solving. Contemporary Psychology "
                "1973; 18: 1-9.",
            title="Review of Human Problem Solving", author="Axten S", year=1973,
            embedded_dois=[], journal="Contemporary Psychology", volume="18", pages="1-9")
        candidate = dict(doi="10.1037/h002", title="Human Problem Solving",
                         authors=["Newell A", "Simon H"], year=1972, years=[1972],
                         kind="journal-article", source="crossref")
        self.assertFalse(dofe.prefix_author_evidence(review, candidate))
        verdict = dofe.assess(review, candidate)
        self.assertFalse(verdict["author_ok"])
        self.assertFalse(verdict["author_prefix_ok"])
        self.assertFalse(verdict["confirmed"])

    def test_the_truncated_author_now_confirms(self):
        verdict = dofe.assess(_icra_ref(), _icra_candidate())
        self.assertTrue(verdict["author_prefix_ok"])
        self.assertTrue(verdict["author_ok"])
        self.assertTrue(verdict["confirmed"])

    def test_a_genuinely_different_author_is_still_rejected(self):
        verdict = dofe.assess(_icra_ref(), _icra_candidate(authors=["Zhao L"]))
        self.assertFalse(verdict["author_ok"])
        self.assertFalse(verdict["author_prefix_ok"])
        self.assertFalse(verdict["confirmed"])

    def test_the_prefix_path_is_skipped_when_the_author_already_matches(self):
        verdict = dofe.assess(_icra_ref(author="Hargraves CR"), _icra_candidate())
        self.assertTrue(verdict["author_ok"])
        self.assertFalse(verdict["author_prefix_ok"])


# --------------------------------------------------------------------------- #
# 2. 短标题高证据放行
# --------------------------------------------------------------------------- #
TITLE_SHORT = "Certified Grasping"


def _short_ref(**kwargs):
    base = dict(number="1", raw="Hargraves CR. Certified Grasping. arXiv:1909.03985. 2019.",
                title=TITLE_SHORT, author="Hargraves CR", year=2019,
                embedded_dois=[], journal="", volume="", pages="")
    base.update(kwargs)
    return dofe.Reference(**base)


def _short_candidate(**kwargs) -> dict:
    base = dict(doi="10.48550/arxiv.1909.03985", title=TITLE_SHORT,
                authors=["Hargraves CR"], year=2019, years=[2019],
                kind="preprint", source="arxiv")
    base.update(kwargs)
    return base


class ShortTitleLift(unittest.TestCase):
    def test_two_word_exact_title_with_an_embedded_doi_confirms(self):
        verdict = dofe.assess(_short_ref(embedded_dois=["10.48550/arxiv.1909.03985"]),
                              _short_candidate())
        self.assertTrue(verdict["short_title_lift"])
        self.assertTrue(verdict["confirmed"])

    def test_an_arxiv_doi_alone_is_publication_evidence(self):
        verdict = dofe.assess(_short_ref(), _short_candidate())
        self.assertTrue(verdict["short_title_lift"])
        self.assertTrue(verdict["confirmed"])

    def test_volume_and_page_evidence_promotes_it_through_the_existing_branch(self):
        # 卷页/刊名吻合时 safe_title 已被既有的 publication_match 分支提升，
        # 不再需要 short-title lift —— 两条路都不允许"无证据放行"。
        ref = _short_ref(raw="Hargraves CR. Certified Grasping. Journal of Testing "
                             "12, 101-110 (2019).",
                         journal="Journal of Testing", volume="12", pages="101-110")
        candidate = _short_candidate(doi="10.1234/x", kind="journal-article",
                                     venue="Journal of Testing", volume="12",
                                     page="101-110")
        verdict = dofe.assess(ref, candidate)
        self.assertEqual(verdict["expected_type"], "journal-article")
        self.assertTrue(verdict["publication_ok"], verdict)
        self.assertFalse(verdict["short_title_lift"])
        self.assertTrue(verdict["confirmed"])

    def test_a_short_book_title_without_evidence_stays_unconfirmed(self):
        ref = _short_ref(raw="Smith J. Certified Grasping. 2019.", author="Smith J")
        candidate = _short_candidate(doi="10.9999/book", authors=["Smith J"], kind="book")
        verdict = dofe.assess(ref, candidate)
        self.assertFalse(verdict["short_title_lift"])
        self.assertFalse(verdict["confirmed"])

    def test_a_short_title_still_needs_the_author(self):
        ref = _short_ref(raw="Zhao L. Certified Grasping. arXiv:1909.03985. 2019.",
                         author="Zhao L", embedded_dois=["10.48550/arxiv.1909.03985"])
        verdict = dofe.assess(ref, _short_candidate())
        self.assertFalse(verdict["short_title_lift"])
        self.assertFalse(verdict["confirmed"])

    def test_a_short_title_still_needs_the_same_year(self):
        verdict = dofe.assess(_short_ref(embedded_dois=["10.48550/arxiv.1909.03985"]),
                              _short_candidate(year=2020, years=[2020]))
        self.assertFalse(verdict["short_title_lift"])
        self.assertFalse(verdict["confirmed"])

    def test_an_inexact_short_title_is_not_lifted(self):
        verdict = dofe.assess(_short_ref(embedded_dois=["10.48550/arxiv.1909.03985"]),
                              _short_candidate(title="Certified Grasp"))
        self.assertLess(verdict["title_score"], 0.99)
        self.assertFalse(verdict["short_title_lift"])

    def test_a_too_short_title_is_not_lifted(self):
        # 归一化后不足 14 字符（"Robot Grasp"）不在放行范围
        ref = _short_ref(title="Robot Grasp", raw="Hargraves CR. Robot Grasp. 2019.",
                         embedded_dois=["10.9/x"])
        verdict = dofe.assess(ref, _short_candidate(title="Robot Grasp", kind="journal-article"))
        self.assertFalse(verdict["short_title_lift"])
        self.assertFalse(verdict["confirmed"])

    def test_a_three_word_title_uses_the_normal_path(self):
        ref = _short_ref(title="Certified Grasping Systems Here",
                         raw="Hargraves CR. Certified Grasping Systems Here. 2019.")
        verdict = dofe.assess(ref, _short_candidate(title="Certified Grasping Systems Here"))
        self.assertFalse(verdict["short_title_lift"])
        self.assertTrue(verdict["confirmed"])


# --------------------------------------------------------------------------- #
# 3. 跨页重复页眉/页脚剥离
# --------------------------------------------------------------------------- #
HEADER = "BLUEPRINTS FOR COMPLEX LEARNING"


def _two_page_doc() -> list[Line]:
    lines: list[Line] = []
    for page in (1, 2):
        lines.append(_line(HEADER, page=page, y0=8.0))
        lines.append(_line("AAH GRAPHICS", page=page, y0=20.0))
        for index in range(4):
            lines.append(_line("Author%02d J. Measured property in samples %d. "
                               "J Test Biol %d; 12: 101." % (index + page * 10, index,
                                                             2001 + index),
                               page=page, y0=100.0 + index * 14.0))
        lines.append(_line("Page %d of 2" % page, page=page, y0=400.0))
    return lines


class RepeatedFurniture(unittest.TestCase):
    def test_a_header_repeated_on_two_pages_is_removed(self):
        kept = pdf_refs.strip_repeated_furniture(_two_page_doc())
        self.assertNotIn(HEADER, [line.text for line in kept])
        self.assertNotIn("AAH GRAPHICS", [line.text for line in kept])
        self.assertEqual(sorted({line.page for line in kept}), [1, 2])

    def test_a_page_number_footer_is_removed_too(self):
        kept = pdf_refs.strip_repeated_furniture(_two_page_doc())
        self.assertFalse([line for line in kept if line.text.startswith("Page ")])

    def test_a_single_page_document_is_untouched(self):
        lines = _two_page_doc()
        single = [line for line in lines if line.page == 1]
        self.assertEqual(pdf_refs.strip_repeated_furniture(single), single)

    def test_a_line_containing_a_doi_is_never_treated_as_furniture(self):
        lines = []
        for page in (1, 2):
            lines.append(_line("doi:10.1021/acsomega.9b00270", page=page, y0=8.0))
            lines.append(_line("Author%02d J. Measured property in samples 2001." % page,
                               page=page, y0=100.0))
        kept = pdf_refs.strip_repeated_furniture(lines)
        self.assertEqual(len([line for line in kept if "doi" in line.text]), 2)

    def test_a_long_repeated_paragraph_is_kept(self):
        long_text = ("This is a long running paragraph that happens to be repeated "
                     "across pages of the same document and is therefore not a "
                     "header at all but real body text that must survive intact "
                     "because references can look like this")
        self.assertGreater(len(long_text), pdf_refs.FURNITURE_MAX_LEN)
        lines = []
        for page in (1, 2):
            lines.append(_line(long_text, page=page, y0=8.0))
            lines.append(_line("Author%02d J. Measured property in samples 2001." % page,
                               page=page, y0=100.0))
        kept = pdf_refs.strip_repeated_furniture(lines)
        self.assertEqual(len([line for line in kept if line.text == long_text]), 2)

    def test_a_header_between_two_pages_never_becomes_a_fake_entry(self):
        lines = [_line("References", page=1, y0=10.0)]
        lines.extend(_line("Author%02d J. Measured property number %d in samples. "
                           "J Test Biol %d; 12: 101-110." % (index, index, 2001 + index),
                           page=1, y0=100.0 + index * 14.0) for index in range(6))
        lines.append(_line(HEADER, page=2, y0=8.0))
        lines.extend(_line("Author%02d J. Measured property number %d in samples. "
                           "J Test Biol %d; 12: 101-110." % (index + 6, index, 2007 + index),
                           page=2, y0=100.0 + index * 14.0) for index in range(6))
        lines.append(_line(HEADER, page=3, y0=8.0))

        body = pdf_refs.find_section(lines)
        self.assertEqual(len(body), 12, [line.text for line in body])
        self.assertNotIn(HEADER, [line.text for line in body])
        entries = pdf_refs.split_entries(body)
        self.assertTrue(entries)
        self.assertFalse([entry for entry in entries if HEADER in entry.text])
        self.assertEqual(sum(entry.text.count("Measured property") for entry in entries), 12)

    def test_furniture_keys_ignore_case_spacing_and_page_numbers(self):
        self.assertEqual(pdf_refs._furniture_key("Page 3 of 12"),
                         pdf_refs._furniture_key("page 7  of 9"))
        self.assertEqual(pdf_refs._furniture_key("  AAH   Graphics "),
                         pdf_refs._furniture_key("AAH GRAPHICS"))


if __name__ == "__main__":
    unittest.main()
