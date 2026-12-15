"""Deterministic, offline identity extraction for in-place adoption.

Four levels, strongest evidence first:

1. ``adopt_pdf_doi`` — DOI from the PDF metadata, then from the front matter of
   pages 1–2. The reference list is cut off *before* scanning: a cited work's
   DOI must never become this file's DOI.
2. ``adopt_filename_doi`` — ``10.1016_j.baae.2010.02.002.pdf`` and
   ``10.1021__acsomega.9b00270.pdf`` are a DOI that lost its slash to the
   filesystem. Restored, then shape-checked.
3. ``adopt_filename_bib`` — ``Author - Year - Title.pdf`` or ``Year - Title.pdf``.
   A missing author prefix stays ``None``: ADR-0002 forbids inventing one.
4. ``adopt_stem`` — PDF ``metadata.title`` or the bare file stem, flagged
   ``adopt_identity: "unidentified"`` so downstream code knows it is a guess.

Everything here is read-only. The cleaned title is for display and the database;
the file name on disk is never touched.
"""

from __future__ import annotations

import hashlib
import html
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .. import text_utils as _text_utils
from ..discovery import dofe_facade as dofe
from ..discovery.bib_record import extract_first_author_family, normalize_doi

PROBE_VERSION = "lm-adopt-probe/1.0"

#: Minimum text length that still counts as "this PDF has a text layer".
MIN_TEXT_CHARS = 20

#: Only the front matter is evidence. 2,500 characters covers the title block,
#: abstract and the first-page footer that carries ``doi:10.…``.
FRONT_TEXT_LIMIT = 2500

#: Some text must precede the heading; a document that opens with
#: ``References`` is a bibliography, not a paper.
REFERENCE_HEADING_MIN_CONTEXT = 40

_DOI_SHAPE_RE = re.compile(r"^10\.\d{4,9}/\S+$")

_REFERENCE_HEADING_RE = re.compile(
    r"^[ \t]*(?:\d{1,2}[.)]?\s*)?"
    r"(?:references(?:\s+and\s+notes)?|bibliography|literature\s+cited|works\s+cited|"
    r"references\s+and\s+further\s+reading|参考文献)"
    r"[ \t]*$",
    re.IGNORECASE | re.MULTILINE,
)

#: ``10.1016_j.baae.2010.02.002`` / ``10.1021__acsomega.9b00270`` / ``%2F``.
_FILENAME_DOI_RE = re.compile(r"(10\.\d{4,9})(?:__|_|%2[Ff])([^/\\\s]+)")

_YEAR_TOKEN_RE = re.compile(r"^(?:18|19|20|21)\d{2}$")
_SPACED_SEPARATOR_RE = re.compile(r"\s+[-\u2013\u2014]\s+")
#: ``Zhang_-_2020_-_Title`` — dashes whose surrounding spaces became ``_``.
#: Only used as a *retry* when the normal parse finds nothing, so it can never
#: change how a well-formed name is read.
_UNDERSCORE_SEPARATOR_RE = re.compile(r"[_\s]+[-\u2013\u2014][_\s]+")
_PAREN_YEAR_RE = re.compile(
    r"^(?P<author>.+?)\s*\((?P<year>(?:18|19|20|21)\d{2})\)\s*(?P<title>.+)$")

_XREF_RE = re.compile(r"</?xref\b[^>]*>", re.IGNORECASE)
_MARKUP_TAG_RE = re.compile(r"</?(?:i|b|em|strong|sup|sub|scp)>", re.IGNORECASE)

#: Name particles that belong to the family name ("van der Berg").
_NAME_PARTICLES = frozenset({
    "van", "von", "der", "den", "de", "da", "das", "dos", "du", "del", "della",
    "di", "la", "le", "ten", "ter", "bin", "ibn", "al", "el", "st.",
})

_ET_AL_RE = re.compile(r"\s*,?\s*(?:et\s+al\.?|and\s+others)\s*$", re.IGNORECASE)
_INITIALS_RE = re.compile(r"^(?:[A-Z]\.){1,4}$|^[A-Z]{1,4}$")
_GENERIC_TITLE_RE = re.compile(
    r"^(?:discussion|index|masthead|erratum|corrigendum|editorial|preface|"
    r"front\s+matter|back\s+matter|contents|table\s+of\s+contents|cover)$",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_doi(value: str | None) -> str | None:
    """Normalise and shape-check a candidate; ``None`` when it is not a DOI."""
    normalised = normalize_doi(value)
    if not normalised or len(normalised) > 255:
        return None
    if not _DOI_SHAPE_RE.match(normalised):
        return None
    if _looks_truncated(normalised):
        return None
    if not dofe.is_doi(normalised):
        return None
    return normalised


#: A DOI read out of a PDF is often cut by a line break. Every such fragment is a
#: *prefix* of a real DOI, so a shape check accepts it and only the bibliography
#: it fetches reveals the damage — the live audit found 11 of them attached to the
#: wrong work. Three shapes, all rejected at intake instead:
#:   ``10.1146/annurev-biochem-``        cut after the hyphen
#:   ``10.1093/bioinformatics/xxxxx``    the publisher's placeholder template
#:   ``10.1371/journal``                 the journal prefix with no article id
_TRUNCATED_TAIL_RE = re.compile(r"[-_/.:]$")
_PLACEHOLDER_RE = re.compile(r"x{4,}")
#: A suffix that is nothing but letters is a journal, not an article.
_JOURNAL_PREFIX_RE = re.compile(r"^[A-Za-z]+$")


def _looks_truncated(doi: str) -> bool:
    """Is this a fragment of a DOI rather than a DOI?"""
    if _TRUNCATED_TAIL_RE.search(doi):
        return True
    _, _, suffix = doi.partition("/")
    if not suffix:
        return True
    suffix = suffix.split("?", 1)[0].split("#", 1)[0]
    if _PLACEHOLDER_RE.search(suffix):
        return True
    return bool(_JOURNAL_PREFIX_RE.match(suffix))


def clean_title(value: Any) -> str | None:
    """Light cosmetic cleanup for display only — never written back to disk."""
    text = html.unescape(str(value or ""))
    text = _XREF_RE.sub(" ", text)
    text = _MARKUP_TAG_RE.sub(" ", text)
    text = text.replace("_i_", " ").replace("_scp_", " ")
    text = text.replace("\u00ad", "").replace("\u200b", "")
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n.;,")
    if not text:
        return None
    return text[:600]


def strip_reference_section(text: str, limit: int = FRONT_TEXT_LIMIT) -> str:
    """Cut the front matter at the first real ``References`` heading.

    The heading is matched as a *whole line*, so a table-of-contents entry
    (``References ...... 45``) never matches. Two extra guards keep a genuinely
    short front matter intact: at least :data:`REFERENCE_HEADING_MIN_CONTEXT`
    characters must precede it, and a year or a DOI must appear within the next
    300 characters — that is what a bibliography looks like.
    """
    window = str(text or "")[:limit]
    for match in _REFERENCE_HEADING_RE.finditer(window):
        if len(window[:match.start()].strip()) < REFERENCE_HEADING_MIN_CONTEXT:
            continue
        tail = window[match.end():match.end() + 300]
        if not (re.search(r"\b(?:18|19|20|21)\d{2}\b", tail) or "10." in tail):
            continue
        return window[:match.start()]
    return window


# --------------------------------------------------------------------------- #
# filename parsing
# --------------------------------------------------------------------------- #


#: A stem that *is* a DOI, not a name. SICI-era publishers wrote the DOI into
#: the filename with ``/`` flattened to ``_``:
#: ``10.1666_0094-8373(2003)029_0468_clofrt_2.0.co;2``. The parenthesised year
#: inside it looks exactly like ``Author (Year) Title`` to the pattern below, so
#: this has to be caught before any of that runs.
_DOI_LIKE_STEM_RE = re.compile(r"^(?:10\.\d{4,9}[_/\-\s]|doi[_:\s-]*10\.\d{4,9})",
                               re.IGNORECASE)

#: Characters that cannot appear in a family name but do appear in DOIs, SICI
#: numbers and file-system rubble: digits, ``_``, slashes, square brackets.
_NOT_A_NAME_RE = re.compile(r"[\d_\[\]/\\]")
#: URL schemes and identifier prefixes that mean "this is an identifier".
_IDENTIFIER_RE = re.compile(r"(?:https?://|\b10\.\d{4,9}\b|^\s*doi\s*:|\barxiv\s*:)",
                            re.IGNORECASE)

#: Imprints that end up in the PDF ``Author`` field. ``Elsevier`` is not a
#: person, and treating it as one would make every file it touched look like a
#: metadata mismatch — a false positive that refuses to organise a perfectly good
#: PDF. Matched on the whole field so a real author called ``Wiley`` (there are)
#: only loses when the field holds nothing else.
_PUBLISHER_RE = re.compile(
    r"^(?:elsevier|springer(?:[- ]verlag)?|wiley(?:[- ]blackwell)?|john wiley & sons"
    r"|taylor\s*&\s*francis|crc press|ieee|acm|mdpi|frontiers|plos"
    r"|public library of science|bmj|sage(?: publications)?|nature publishing group"
    r"|cambridge university press|oxford university press|harvard university press"
    r"|mit press|princeton university press|american chemical society"
    r"|royal society of chemistry|annual reviews|aaas|american physical society"
    r"|cell press|academic press|karger|thieme|de gruyter|brill|emerald"
    r"|microsoft|adobe|latex|word|unknown|anonymous|author|copyright)\b",
    re.IGNORECASE)


def _looks_like_publisher(candidate: str) -> bool:
    """Is this field a company rather than a person?"""
    text = re.sub(r"\s+", " ", str(candidate or "")).strip(" .,;:")
    if not text:
        return False
    if "&" in text:
        return True
    return bool(_PUBLISHER_RE.match(text))


def _is_doi_like_stem(text: str) -> bool:
    return bool(_DOI_LIKE_STEM_RE.match(str(text or "").strip()))


def _looks_like_author(candidate: str) -> bool:
    """Keep real family names, drop identifiers.

    Hyphens (``Jean-Luc``), apostrophes (``O'Brien``), particles
    (``van der Berg``), diacritics (``Müller``), CJK (``张三``) and trailing
    initials (``Smith J.``) all survive: none of them needs a digit, an
    underscore, a slash or a bracket.
    """
    text = str(candidate or "").strip()
    if not text:
        return False
    if _NOT_A_NAME_RE.search(text) or _IDENTIFIER_RE.search(text):
        return False
    return any(ch.isalpha() for ch in text)


def _author_candidate(raw: str) -> str | None:
    text = _ET_AL_RE.sub("", str(raw or "")).strip(" \t,.;:")
    text = re.sub(r"\s+", " ", text)
    if not text or len(text) > 80:
        return None
    if "," in text:
        return extract_first_author_family(text)
    tokens = [token for token in re.split(r"\s+", text) if token]
    if not tokens:
        return None
    if len(tokens) >= 2 and _INITIALS_RE.match(tokens[-1]):
        # "Smith J." / "Smith JA" — the family name is the first token.
        return extract_first_author_family(text)
    index = len(tokens) - 1
    while index > 0 and tokens[index - 1].casefold() in _NAME_PARTICLES:
        index -= 1
    if index < len(tokens) - 1:
        # "van der Berg" stays whole: the particles are part of the family name.
        candidate = " ".join(tokens[index:]).strip(" .,")
        return candidate or None
    return extract_first_author_family(text)


def _clean_author_prefix(raw: str) -> str | None:
    """The parsed family name, or ``None`` when it is really an identifier."""
    candidate = _author_candidate(raw)
    if candidate is None:
        return None
    return candidate if _looks_like_author(candidate) else None


def _year_of(value: str) -> int | None:
    text = str(value or "").strip().strip("()[]")
    return _text_utils.extract_year(
        text, pattern=re.compile(r"\b((?:18|19|20|21)\d{2})\b"), group=1,
        min_year=1800, max_year=2100)


def parse_filename_identity(stem: str) -> dict:
    """Parse ``Author - Year - Title`` / ``Year - Title`` / ``Author (Year) Title``.

    Returns ``{"first_author_family", "year", "title", "matched"}``. Missing
    pieces stay ``None`` — in particular a ``Year - Title`` name yields no
    author, because there is no author to read (ADR-0002).
    """
    result = _parse_identity_once(str(stem or ""))
    if result["matched"]:
        return result
    text = str(stem or "").strip()
    if not text or _is_doi_like_stem(text):
        return result
    # Wave 12: a name whose separators were flattened to underscores
    # (``Zhang_-_2020_-_Title.pdf``) parses to nothing, which made the
    # conservative planner treat an already-correct file as unstructured and
    # rename it. Retrying with the dashes spaced is additive — it only runs when
    # the normal parse produced nothing at all — and it is what lets the
    # un-rename rule cover ``_`` for `` ``, as the brief requires.
    softened = _UNDERSCORE_SEPARATOR_RE.sub(" - ", text)
    if softened != text:
        retry = _parse_identity_once(softened)
        if retry["matched"]:
            return retry
    # Wave 15: Chinese naming conventions have no spaced dash and often no year.
    cjk = _parse_cjk_filename(text)
    if cjk["matched"]:
        return cjk
    return result


#: A run of CJK is required before the Chinese patterns below may vote.
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_UNDERSCORE_RUN_RE = re.compile(r"_+")
#: Trailing words that make a "name" a document label, not a person:
#: ``……研究_综述.pdf`` is "research overview", not an author called 综述.
_CNKI_NOT_A_NAME_TAIL = ("综述", "修订", "终稿", "附录", "全文", "摘要", "目录",
                         "全文下载", "修改稿", "定稿")


def _is_cjk_name(value: str, *, low: int = 2, high: int = 4) -> bool:
    text = str(value or "").strip()
    return low <= len(text) <= high and all(_CJK_RE.match(ch) for ch in text)


def _parse_cjk_filename(text: str) -> dict:
    """Chinese file names: ``Author_Year_Title`` and CNKI's ``Title_Author``.

    CNKI writes the *title first* and the author last, with no year at all:
    ``基于CRISPR的基因编辑技术研究_张三.pdf``. That shape is only accepted when
    the stem has no spaced dash, no four-digit year, a substantial CJK title
    (>= 4 characters) and a 2–4 character CJK author tail that is not a document
    label — otherwise a legitimately unsplittable title would be sliced in half.
    """
    empty = {"first_author_family": None, "year": None, "title": None, "matched": False}
    text = str(text or "").strip()
    if not text or not _CJK_RE.search(text) or _is_doi_like_stem(text):
        return empty

    parts = [part for part in _UNDERSCORE_RUN_RE.split(text) if part.strip()]
    if len(parts) >= 3 and _YEAR_TOKEN_RE.match(parts[1].strip()):
        head = parts[0].strip()
        title = clean_title(" ".join(parts[2:]))
        author = head if _is_cjk_name(head, low=1, high=4) else _clean_author_prefix(head)
        if author and _CJK_RE.search(str(author)) and title:
            return {"first_author_family": author, "year": int(parts[1].strip()),
                    "title": title, "matched": True}

    if " - " not in text and not re.search(r"\b(?:18|19|20|21)\d{2}\b", text):
        left, _, right = text.rpartition("_")
        left, right = left.strip(), right.strip()
        if (_CJK_RE.search(left) and len(left) >= 4 and _is_cjk_name(right)
                and not right.endswith(_CNKI_NOT_A_NAME_TAIL)
                and _looks_like_author(right)):
            title = clean_title(left)
            if title:
                return {"first_author_family": right, "year": None,
                        "title": title, "matched": True}
    return empty


def _parse_identity_once(text: str) -> dict:
    """One parse attempt; :func:`parse_filename_identity` may retry it."""
    text = str(text or "").strip()
    result = {"first_author_family": None, "year": None, "title": None, "matched": False}
    if not text:
        return result

    if _is_doi_like_stem(text):
        # A DOI is not "Author (Year) Title": parsing it would manufacture an
        # author such as ``029_0468_clofrt_2.0.co;2`` and then a ``10`` folder
        # (ADR-0002: never invent an author). The DOI reader handles these.
        return result

    parenthesised = _PAREN_YEAR_RE.match(text)
    if parenthesised:
        author = _clean_author_prefix(parenthesised.group("author"))
        title = clean_title(parenthesised.group("title"))
        if title:
            result.update(first_author_family=author, year=int(parenthesised.group("year")),
                          title=title, matched=True)
            return result

    parts = _SPACED_SEPARATOR_RE.split(text, maxsplit=2)
    if len(parts) >= 3 and _year_of(parts[1]) is not None:
        title = clean_title(parts[2])
        if title:
            result.update(first_author_family=_clean_author_prefix(parts[0]),
                          year=_year_of(parts[1]), title=title, matched=True)
            return result
    if len(parts) >= 2 and _YEAR_TOKEN_RE.match(parts[0].strip()):
        title = clean_title(parts[1] if len(parts) == 2 else " - ".join(parts[1:]))
        if title:
            result.update(first_author_family=None, year=int(parts[0].strip()),
                          title=title, matched=True)
    return result


def doi_from_filename(stem: str) -> str | None:
    """Restore a DOI whose ``/`` became ``_`` or ``__`` in the file name."""
    for match in _FILENAME_DOI_RE.finditer(str(stem or "")):
        registrant, suffix = match.group(1), match.group(2).rstrip(".")
        if len(suffix) < 4:
            continue
        if not re.search(r"[A-Za-z.]", suffix):
            continue
        candidate = _valid_doi("%s/%s" % (registrant, suffix))
        if candidate:
            return candidate
    return None


# --------------------------------------------------------------------------- #
# PDF probing
# --------------------------------------------------------------------------- #


def _pymupdf():
    """Lazy import; ``import pymupdf`` avoids the legacy ``fitz`` alias."""
    try:
        import pymupdf  # type: ignore
    except ImportError:  # pragma: no cover - the PDF extra is installed here
        try:
            import fitz as pymupdf  # type: ignore
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("E_PDF_BACKEND") from exc
    return pymupdf


@dataclass
class PdfProbe:
    """Read-only technical state of one PDF, plus its front matter text."""

    path: str
    size_bytes: int = 0
    sha256: str = ""
    page_count: int = 0
    has_text_layer: bool = False
    is_image_scan: bool = False
    encrypted: bool = False
    corrupt: bool = False
    metadata: dict = field(default_factory=dict)
    front_text: str = ""
    detail: str = ""

    @property
    def tech_state(self) -> str:
        """``VERIFIED`` / ``SINGLE_PAGE`` / ``SCAN`` / ``CORRUPT`` (Phase A spec)."""
        if self.corrupt:
            return "CORRUPT"
        if self.page_count == 1:
            return "SINGLE_PAGE"
        if self.is_image_scan:
            return "SCAN"
        return "VERIFIED"

    def as_cache_row(self) -> dict:
        return {
            "status": self.tech_state,
            "page_count": self.page_count,
            "has_text_layer": self.has_text_layer,
            "is_image_scan": self.is_image_scan,
            "anomalies": [] if not self.corrupt else [self.detail or "CORRUPT"],
            "metadata": self.metadata,
            "text_sample": self.front_text[:5000],
        }


def probe_pdf(path: Path | str) -> PdfProbe:
    """Hash the file and read pages 1–2. Never renders, never writes."""
    target = Path(path)
    probe = PdfProbe(path=str(target))
    try:
        stat = os.stat(target)
    except OSError as exc:
        probe.corrupt = True
        probe.detail = "stat failed: %s" % exc.__class__.__name__
        return probe
    probe.size_bytes = int(stat.st_size)
    if probe.size_bytes == 0:
        probe.corrupt = True
        probe.detail = "empty file"
        return probe
    try:
        probe.sha256 = sha256_of(target)
    except OSError as exc:
        probe.corrupt = True
        probe.detail = "unreadable: %s" % exc.__class__.__name__
        return probe

    document = None
    try:
        pymupdf = _pymupdf()
        document = pymupdf.open(str(target))
        if getattr(document, "needs_pass", False):
            probe.encrypted = True
            probe.corrupt = True
            probe.detail = "password required"
            return probe
        probe.page_count = int(document.page_count or 0)
        if probe.page_count <= 0:
            probe.corrupt = True
            probe.detail = "zero pages"
            return probe
        try:
            probe.metadata = {str(key): str(value)
                              for key, value in (document.metadata or {}).items()
                              if value not in (None, "")}
        except Exception:  # noqa: BLE001 - metadata is optional evidence
            probe.metadata = {}

        chunks = []
        page_images = False
        for index in range(min(2, probe.page_count)):
            try:
                chunks.append(document.load_page(index).get_text("text") or "")
            except Exception:  # noqa: BLE001 - a broken page means a broken file
                probe.corrupt = True
                probe.detail = "page %d unreadable" % index
                return probe
        try:
            page_images = bool(document.load_page(0).get_images(full=True))
        except Exception:  # noqa: BLE001 - absence of image info is not fatal
            page_images = False

        text = "\n".join(chunks)
        probe.front_text = text
        probe.has_text_layer = len(text.strip()) >= MIN_TEXT_CHARS
        probe.is_image_scan = (not probe.has_text_layer) and page_images
        probe.detail = "pages=%d" % probe.page_count
        return probe
    except Exception as exc:  # noqa: BLE001 - any open failure is a corrupt file
        probe.corrupt = True
        probe.detail = type(exc).__name__
        return probe
    finally:
        if document is not None:
            try:
                document.close()
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------------------- #
# identity
# --------------------------------------------------------------------------- #


@dataclass
class Identity:
    doi: str | None = None
    title: str | None = None
    first_author_family: str | None = None
    year: int | None = None
    method: str = "adopt_stem"
    evidence: dict = field(default_factory=dict)
    #: ``cstr`` / ``article_no`` (and ``doi`` when printed) lifted from the PDF's
    #: own front page. Empty for English PDFs; essential for Chinese ones.
    external_ids: dict = field(default_factory=dict)

    @property
    def unidentified(self) -> bool:
        return self.method == "adopt_stem" and not self.doi

    @property
    def evidence_method(self) -> str:
        """Map onto the closed ``identity_evidence.method`` CHECK domain.

        The v1 schema only accepts ``MATCHED_BY_DOI`` /
        ``MATCHED_BY_COMPOSITE_EVIDENCE`` / ``CONFLICT`` /
        ``INSUFFICIENT_EVIDENCE``. The precise adopt method is preserved in
        ``evidence_json.adopt_method`` so an existing portable database keeps
        working without a destructive table rebuild.
        """
        if self.method in ("adopt_pdf_doi", "adopt_filename_doi", "adopt_online_verified"):
            return "MATCHED_BY_DOI"
        if self.method == "adopt_filename_bib":
            return "MATCHED_BY_COMPOSITE_EVIDENCE"
        return "INSUFFICIENT_EVIDENCE"

    def bib(self) -> dict:
        payload = {
            "adopt_method": self.method,
            "adopt_identity": "unidentified" if self.unidentified else "identified",
        }
        if not self.doi:
            payload["adopt_doi_pending"] = True
        if self.evidence.get("metadata_mismatch"):
            payload["adopt_metadata_mismatch"] = True
            payload["adopt_metadata_mismatch_detail"] = self.evidence["metadata_mismatch"]
        if self.external_ids:
            payload["external_ids"] = dict(self.external_ids)
        return payload


def _doi_from_metadata(metadata: dict) -> str | None:
    for key in ("doi", "subject", "keywords", "title", "author", "creator"):
        value = metadata.get(key)
        if not value:
            continue
        for match in dofe.DOI_RE.finditer(str(value)):
            candidate = _valid_doi(dofe.tidy_doi(match.group()))
            if candidate:
                return candidate
    return None


def doi_from_front_text(text: str) -> str | None:
    window = strip_reference_section(text)
    for match in dofe.DOI_RE.finditer(window):
        candidate = _valid_doi(dofe.tidy_doi(match.group()))
        if candidate:
            return candidate
    return None


#: CSTR — the Chinese Science and Technology Resource identifier — on a Chinese
#: front page: ``CSTR: 32123.14.XXXX-YYYY``. A non-DOI work needs *some* stable
#: identifier, and this is the one Chinese journals print.
_CSTR_RE = re.compile(r"CSTR\s*[:：]\s*(\d{4,6}\.\d{2}\.[^\s,;，；]+)", re.IGNORECASE)
#: ``文章编号`` (article number) as printed by Chinese journals:
#: ``文章编号：0253-2239(2024)03-0123-07``.
_ARTICLE_NO_RE = re.compile(r"文章编号\s*[:：]\s*([0-9A-Za-z\-()]+)")


def external_ids_from_front_text(text: str) -> dict:
    """Non-DOI identifiers printed on a Chinese journal's front page.

    ``doi`` is included so one scan answers "what identity does this PDF carry?",
    but callers usually pop it: a DOI has its own resolution path. ``cstr`` and
    ``article_no`` are the identifiers that let a Chinese paper be deduplicated
    even when no DOI exists at all.
    """
    window = strip_reference_section(text)
    out: dict = {}
    doi = doi_from_front_text(window)
    if doi:
        out["doi"] = doi
    match = _CSTR_RE.search(window)
    if match:
        out["cstr"] = match.group(1).strip(" .,;，；")
    match = _ARTICLE_NO_RE.search(window)
    if match:
        out["article_no"] = match.group(1).strip(" .,;，；")
    return out


def _filename_conflict(parsed: dict, probe: PdfProbe):
    """Does the PDF describe a different paper than its own file name?

    Stage A of the DOI guard, offline half. A file called
    ``Ganel - 2017 - SVScore.pdf`` whose embedded metadata says
    ``OPAL: a machine learning approach`` is either the wrong PDF or a PDF that
    inherited somebody else's metadata — both are worth flagging before any
    bibliography is attached to it.

    Deliberately narrow, because embedded metadata is *usually* junk:

    * the file name must parse as ``Author - Year - Title`` (nothing to compare
      otherwise);
    * the embedded title must be substantive (≥ 3 significant words) and must not
      look like an identifier or a file name — ``Microsoft Word - draft.doc`` is
      not a title;
    * the embedded author only votes if it looks like a person's name at all;
      publishers put ``Elsevier`` there, and an unusable author means *unknown*,
      not *mismatched*.
    """
    from ..archive import metadata_guard

    if not parsed.get("matched") or not parsed.get("title"):
        return None
    title = clean_title(probe.metadata.get("title"))
    if not title or _IDENTIFIER_RE.search(title):
        return None
    if len(metadata_guard.title_tokens(title)) < metadata_guard.MIN_TITLE_WORDS:
        return None
    author = clean_title(probe.metadata.get("author"))
    if author and (not _looks_like_author(author) or _looks_like_publisher(author)):
        author = None
    return metadata_guard.check(
        metadata_guard.Record(author=parsed.get("first_author_family"),
                              year=parsed.get("year"), title=parsed.get("title")),
        metadata_guard.Record(author=author, year=None, title=title))


def identify(path: Path | str, probe: PdfProbe | None = None) -> Identity:
    """Run the four levels and return the strongest identity available."""
    target = Path(path)
    probe = probe or probe_pdf(target)
    stem = target.stem
    parsed = parse_filename_identity(stem)
    metadata_title = clean_title(probe.metadata.get("title"))
    evidence: dict = {
        "rel_path": None,
        "file_name": target.name,
        "size_bytes": probe.size_bytes,
        "sha256": probe.sha256,
        "metadata_title": metadata_title,
        "filename": {"year": parsed["year"],
                     "first_author_family": parsed["first_author_family"],
                     "title": parsed["title"]},
    }

    doi = _doi_from_metadata(probe.metadata)
    source = "adopt_pdf_doi" if doi else None
    external_ids = external_ids_from_front_text(probe.front_text)
    front_doi = external_ids.pop("doi", None)
    if doi is None and front_doi:
        doi = front_doi
        source = "adopt_pdf_doi"
    if doi is None:
        doi = doi_from_filename(stem)
        source = "adopt_filename_doi" if doi else None

    if parsed["matched"]:
        title = parsed["title"] or metadata_title or clean_title(stem)
        author = parsed["first_author_family"]
        year = parsed["year"]
        method = source or "adopt_filename_bib"
    else:
        title = metadata_title or clean_title(stem)
        author = None
        year = None
        method = source or "adopt_stem"

    evidence["doi_source"] = source
    conflict = _filename_conflict(parsed, probe)
    if conflict is not None and conflict.mismatch:
        evidence["metadata_mismatch"] = conflict.detail()
    return Identity(doi=doi, title=title, first_author_family=author, year=year,
                    method=method, evidence=evidence, external_ids=external_ids)


__all__ = [
    "FRONT_TEXT_LIMIT",
    "Identity",
    "PROBE_VERSION",
    "PdfProbe",
    "clean_title",
    "doi_from_filename",
    "doi_from_front_text",
    "external_ids_from_front_text",
    "identify",
    "parse_filename_identity",
    "probe_pdf",
    "sha256_of",
    "strip_reference_section",
]
