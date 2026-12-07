"""One answer to "does this bibliography contradict the file it is attached to?"

A DOI lifted out of a PDF is not proof that the PDF *is* that paper. Editorial
front matter, review articles and copy-pasted reference lists all carry DOIs
that belong to somebody else, and the failure is quiet: ``Ganel - 2017 -
SVScore`` acquires the bibliography of ``Sharma - 2018 - OPAL``, and the next
organise plan confidently renames the file into a folder nobody will look in.

Both stages that can attach a bibliography ask *this* module, so a rule fixed in
one place is fixed everywhere:

* Stage A — :mod:`litman.adoption.enrich` before an OpenAlex record is allowed to
  overwrite a work, and :mod:`litman.adoption.extract` when a PDF's own embedded
  title disagrees with its file name.
* Stage B — :mod:`litman.archive.planner` before it emits a ``MOVE``.

The test is deliberately conservative. A mismatch needs **both** a surname that
shares no token and a significant-word title overlap below 25%. Anything that
still reads as "probably the same paper" passes through untouched: refusing to
organise a correct file is also a failure, just a louder one.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from ..validation.identity import cjk_bigrams

#: The one code the UI and the review list key on.
CODE = "E_METADATA_MISMATCH"

#: A title with fewer significant words than this cannot vote: ``Editorial``,
#: ``Introduction`` and ``Erratum`` overlap with everything.
MIN_TITLE_WORDS = 3

#: Below this share of shared significant words, two titles are about different
#: things. 0.25 catches ``SVScore`` vs ``OPAL`` (0.0) and stays clear of
#: ``Deep learning for X`` vs ``Deep learning for Y`` (~0.75).
MIN_OVERLAP = 0.25

#: A title pair that shares *nothing* is a mismatch even when the surnames agree.
#: Measured on the live library: a wrong DOI overwrote a work's ``title`` while
#: the original ``first_author_family`` survived, so ``Morwood - 2004 -
#: Archaeology and age of a new hominin from Flores`` was about to be renamed to
#: ``Morwood - 2004 - Unusual activity of the Sun during recent decades``.
#: Both sides need at least this many significant words before the rule may fire:
#: short titles collide by accident (``Metapopulation Biology`` vs ``Population
#: Biology`` share one word out of two), so they are left to the surname.
MIN_UNRELATED_WORDS = 4

#: Two titles sharing less than this are "not about the same thing". An eighth
#: rather than zero, so a single shared generic word (``analysis``, ``model``)
#: does not rescue an otherwise unrelated pair.
UNRELATED_OVERLAP = 0.08

#: Articles, prepositions and file-format rubble — and nothing else. ``preprint``,
#: ``supplementary``, ``review``, ``analysis`` and ``version`` are *not* here:
#: they change what a document is, so a title that carries one is a different
#: title, and dropping them would let a preprint masquerade as the published PDF.
_STOPWORDS = frozenset("""
a an and are as at be been being by for from has have had in into is it its of
on onto or over the their there these this those to under was were which will
with within without via using used use et al doi pdf epub
""".split())

_MARKUP_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*\b[^>]*>")
_NON_WORD_RE = re.compile(r"[^0-9a-z\u4e00-\u9fff]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
#: Latin text is tokenised separately from the CJK bigrams so a mixed title
#: (``基于CRISPR的基因编辑``) yields *both* ``crispr`` and Chinese bigrams instead
#: of one unusable glued token.
_LATIN_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_PDF_SUFFIX_RE = re.compile(r"\.pdf$", re.IGNORECASE)


def fold(text: Any) -> str:
    """NFKD, drop combining marks, casefold — the comparison's only normal form."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.casefold()


def _words(text: Any) -> list:
    cleaned = _MARKUP_RE.sub(" ", str(text or ""))
    cleaned = cleaned.replace("_", " ")
    return [word for word in _NON_WORD_RE.split(fold(cleaned)) if word]


def name_tokens(name: Any) -> set:
    """Surname tokens; one-letter initials are dropped, particles are kept.

    Keeping ``van``/``de``/``al`` is what makes ``van Dijk`` match ``Dijk`` and
    ``Abid Ali`` match ``Ali`` — the intersection does the work, so a particle on
    one side alone is harmless. Two-character tokens stay (``Li``, ``Wu``).
    """
    return {token for token in _words(name) if len(token) >= 2}


def _compact(name: Any) -> str:
    return "".join(_words(name))


def author_matches(left: Any, right: Any) -> bool | None:
    """``True`` / ``False`` when both sides are usable, ``None`` when they are not.

    ``None`` is not "no match": a ``Year - Title.pdf`` file has no author to
    compare, and treating that as a mismatch would flag every such file.

    Chinese names are compared by surname, including **across scripts**: a
    Chinese PDF is often named ``张三 - 2024 - …`` while Crossref/OpenAlex list
    ``Zhang``. Falling back to "no token shared" there would refuse to organise
    a correct bilingual file, so ``张三`` vs ``Zhang`` is a match and
    ``张三`` vs ``Li`` is not.
    """
    if has_cjk(left) or has_cjk(right):
        return _author_matches_cjk(left, right)
    mine, theirs = name_tokens(left), name_tokens(right)
    if not mine or not theirs:
        return None
    if mine & theirs:
        return True
    a, b = _compact(left), _compact(right)
    if not a or not b:
        return None
    if a == b:
        return True
    # ``O'Brien`` vs ``OBrien``, ``Adiego-Pérez`` vs ``AdiegoPerez``: the
    # apostrophe/diacritic/hyphen split leaves different token lists but the
    # same letters. Four characters is the floor that keeps ``Li`` out of ``Lin``.
    if len(a) >= 4 and len(b) >= 4 and (a in b or b in a):
        return True
    return False


def _author_matches_cjk(left: Any, right: Any) -> bool | None:
    """Surname comparison when at least one side is Chinese.

    Same script: ``张三`` = ``张三``, ``张三`` ≈ ``张`` (one is the surname alone),
    ``张三`` ≠ ``李四``. Cross script: the Chinese side is romanised through the
    surname table and compared to the Latin family name — ``张三`` ≈ ``Zhang``,
    ``张三`` ≠ ``Li``. An unknown surname returns ``None`` (cannot judge) rather
    than ``False`` (a mismatch verdict needs evidence).
    """
    from . import zh_pinyin

    left_text = str(left or "").strip()
    right_text = str(right or "").strip()
    if not left_text or not right_text:
        return None
    left_cjk = zh_pinyin.has_cjk(left_text)
    right_cjk = zh_pinyin.has_cjk(right_text)

    if left_cjk and right_cjk:
        a = "".join(_CJK_RE.findall(left_text))
        b = "".join(_CJK_RE.findall(right_text))
        if not a or not b:
            return None
        if a == b:
            return True
        # A surname-only record (``张``) against a full name (``张三``) is the
        # normal shape of a truncated bibliography entry.
        if len(a) == 1 or len(b) == 1:
            return a[0] == b[0]
        return a.startswith(b) or b.startswith(a)

    cjk_text, latin_text = (left_text, right_text) if left_cjk else (right_text, left_text)
    found = zh_pinyin.extract_zh_surname(cjk_text)
    if found is None:
        return None
    surname = found[1].casefold()
    latin_compact = _compact(latin_text)
    if not latin_compact:
        return None
    if latin_compact.startswith(surname):
        return True
    # ``Zhang, Wei`` / ``Wei Zhang`` / ``ZHANG W``: the surname is one token.
    tokens = {token.casefold() for token in name_tokens(latin_text)}
    return surname in tokens


def title_tokens(title: Any) -> set:
    """Significant tokens: Latin words, plus overlapping CJK bigrams.

    Chinese has no spaces, so the word-splitter used for English returned one
    giant token per run and every comparison degenerated to 0 or 1. The bigrams
    come from :func:`litman.validation.identity.cjk_bigrams` — the very function
    the identity gate scores titles with, so "the same Chinese title" means the
    same thing at match time and at rename time. Mixed titles keep their Latin
    words too (``基于CRISPR的基因编辑`` → ``crispr`` + bigrams), which is what
    makes a Chinese PDF match an English bibliography entry.
    """
    folded = fold(_MARKUP_RE.sub(" ", str(title or ""))).replace("_", " ")
    tokens: set = cjk_bigrams(folded)
    for word in _LATIN_WORD_RE.findall(folded):
        if len(word) >= 2 and word not in _STOPWORDS:
            tokens.add(word)
    return tokens


def normalize_title(title: Any) -> str:
    """Markup-free, diacritic-free, lower-case, single-spaced title text."""
    return " ".join(_words(title))


def title_overlap(left: Any, right: Any) -> float | None:
    """Shared significant words over the *smaller* set.

    Dividing by the smaller side makes "short title fully contained in the long
    one" score 1.0, which is exactly the truncation case we want to call a match.
    """
    mine, theirs = title_tokens(left), title_tokens(right)
    if not mine or not theirs:
        return None
    return round(len(mine & theirs) / min(len(mine), len(theirs)), 4)


def title_similarity(left: Any, right: Any) -> float | None:
    """Shared significant words over the *larger* set.

    The symmetric twin of :func:`title_overlap`, and the one to use when the
    question is "are these the same title", not "is one contained in the other".
    With the smaller denominator, appending ``(preprint)`` to a one-word title
    would score 1.0 — a file markedly different from its canonical name would be
    left alone. Dividing by the larger side makes the extra word cost something.
    """
    mine, theirs = title_tokens(left), title_tokens(right)
    if not mine or not theirs:
        return None
    return round(len(mine & theirs) / max(len(mine), len(theirs)), 4)


def titles_unrelated(left: Any, right: Any, *, min_words: int = MIN_UNRELATED_WORDS,
                     threshold: float = UNRELATED_OVERLAP) -> bool:
    """Two substantial titles that share almost no vocabulary at all.

    Only fires when **both** sides carry at least ``min_words`` significant words
    — a two-word title cannot prove unrelatedness, and ``Metapopulation Biology``
    vs ``Population Biology`` would otherwise be "50% identical" and "0% alike"
    depending on which denominator you picked.
    """
    mine, theirs = title_tokens(left), title_tokens(right)
    if len(mine) < min_words or len(theirs) < min_words:
        return False
    overlap = title_overlap(left, right)
    similarity = title_similarity(left, right)
    if overlap is None or similarity is None:
        return False
    return overlap < threshold and similarity < threshold


@dataclass(frozen=True)
class Record:
    """The three fields a file name or a bibliographic record can disagree on."""

    author: str | None = None
    year: int | None = None
    title: str | None = None


@dataclass(frozen=True)
class Verdict:
    """Everything a caller may want to show, including *why* it decided."""

    code: str = ""
    reason: str = ""
    author_match: bool | None = None
    title_overlap: float | None = None
    disk: Record = Record()
    candidate: Record = Record()
    disk_title_words: int = 0
    year_delta: int | None = None

    @property
    def mismatch(self) -> bool:
        return self.code == CODE

    def detail(self) -> dict:
        """JSON-safe payload for ``bib_json`` and ``review_required``."""
        return {
            "code": self.code,
            "reason": self.reason,
            "author_match": self.author_match,
            "title_overlap": self.title_overlap,
            "disk_title_words": self.disk_title_words,
            "year_delta": self.year_delta,
            "disk": {"author": self.disk.author, "year": self.disk.year,
                     "title": self.disk.title},
            "candidate": {"author": self.candidate.author,
                          "year": self.candidate.year,
                          "title": self.candidate.title},
        }


def check(disk: Record, candidate: Record, *, min_words: int = MIN_TITLE_WORDS,
          min_overlap: float = MIN_OVERLAP) -> Verdict:
    """Compare a file name against a bibliography. Conservative by design."""
    words = title_tokens(disk.title)
    if not disk.title or not candidate.title:
        return Verdict(reason="title_unavailable", disk=disk, candidate=candidate,
                       disk_title_words=len(words))
    if len(words) < min_words:
        # ``Author - 2017 - Editorial.pdf`` cannot carry the decision.
        return Verdict(reason="disk_title_too_short", disk=disk, candidate=candidate,
                       disk_title_words=len(words))

    match = author_matches(disk.author, candidate.author)
    overlap = title_overlap(disk.title, candidate.title)
    delta = None
    if disk.year and candidate.year:
        delta = abs(int(disk.year) - int(candidate.year))

    if match is None:
        return Verdict(reason="author_unavailable", author_match=None,
                       title_overlap=overlap, disk=disk, candidate=candidate,
                       disk_title_words=len(words), year_delta=delta)
    if match:
        # A surname is not proof when the titles have nothing in common: a wrong
        # DOI overwrites ``title`` and leaves the original author in place, so
        # ``Morwood - 2004`` would otherwise carry somebody else's paper.
        if titles_unrelated(disk.title, candidate.title):
            return Verdict(code=CODE, reason="title_completely_unrelated",
                           author_match=True, title_overlap=overlap,
                           disk=disk, candidate=candidate,
                           disk_title_words=len(words), year_delta=delta)
        return Verdict(reason="author_match", author_match=True, title_overlap=overlap,
                       disk=disk, candidate=candidate, disk_title_words=len(words),
                       year_delta=delta)
    if overlap is None:
        return Verdict(reason="overlap_unavailable", author_match=False,
                       title_overlap=None, disk=disk, candidate=candidate,
                       disk_title_words=len(words), year_delta=delta)
    if overlap >= min_overlap:
        # Same first author is absent, but the works share enough vocabulary
        # (a corrigendum, a renamed preprint) that a rename is still legitimate.
        return Verdict(reason="title_match", author_match=False, title_overlap=overlap,
                       disk=disk, candidate=candidate, disk_title_words=len(words),
                       year_delta=delta)
    return Verdict(code=CODE, reason="author_and_title_disagree", author_match=False,
                   title_overlap=overlap, disk=disk, candidate=candidate,
                   disk_title_words=len(words), year_delta=delta)


def from_filename(value: Any) -> Record:
    """Parse ``<XX>/<Author> - <Year> - <Title>.pdf`` out of a path or a name.

    Returns an empty :class:`Record` for anything that is not a structured name
    (a DOI stem, a bare title, a two-segment path whose last part has no author),
    which is what keeps the guard from voting on files it cannot read.
    """
    text = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    stem = _PDF_SUFFIX_RE.sub("", text)
    if not stem:
        return Record()
    # Imported lazily: ``adoption.extract`` is imported by the adoption package,
    # which itself imports ``archive.planner``. A module-level import here would
    # close that loop at the wrong moment.
    from ..adoption.extract import parse_filename_identity

    parsed = parse_filename_identity(stem)
    if not parsed.get("matched"):
        return Record()
    return Record(author=parsed.get("first_author_family"),
                  year=parsed.get("year"),
                  title=parsed.get("title"))


def has_cjk(text: Any) -> bool:
    return bool(_CJK_RE.search(str(text or "")))


__all__ = [
    "CODE",
    "MIN_OVERLAP",
    "MIN_TITLE_WORDS",
    "MIN_UNRELATED_WORDS",
    "UNRELATED_OVERLAP",
    "Record",
    "Verdict",
    "author_matches",
    "check",
    "fold",
    "from_filename",
    "has_cjk",
    "name_tokens",
    "normalize_title",
    "title_overlap",
    "title_similarity",
    "title_tokens",
    "titles_unrelated",
]
