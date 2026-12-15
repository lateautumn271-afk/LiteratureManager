"""Small pure-stdlib text helpers shared across modules (P2 Wave 49A).

The same handful of helpers had been copied into a dozen modules with subtly
different edge behaviour. Each shared variant lives here once; callers keep
their original function names as thin wrappers so return types and boundary
behaviour stay bit-for-bit identical.

* :func:`has_cjk` — any BMP CJK ideograph.
* :func:`title_similarity` — significant-token containment over the larger set
  (``float | None``; ``None`` when either title has no significant tokens).
* :func:`word_title_similarity` — folded word-set containment (``float``; ``0.0``
  when either side has no words), as used by the identity gate.
* :func:`dofe_title_similarity` — character + token blend matching
  ``DOFE_v6.title_similarity`` without importing the heavy resolver.
* :func:`extract_year` — first year match under an explicit pattern/range.
* :func:`utc_now_iso` — second-precision UTC timestamp ending in ``Z``.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from datetime import datetime, timezone

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def has_cjk(text) -> bool:
    """True when *text* contains at least one CJK character."""
    return bool(_CJK_CHAR_RE.search(str(text or "")))


# --------------------------------------------------------------------------- #
# Token containment (rename guard semantics)
# --------------------------------------------------------------------------- #

_STOPWORDS = frozenset("""
a an and are as at be been being by for from has have had in into is it its of
on onto or over the their there these this those to under was were which will
with within without via using used use et al doi pdf epub
""".split())

_MARKUP_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*\b[^>]*>")
_LATIN_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_SPACING_DIACRITICS_RE = re.compile(
    r"(?<=[A-Za-z])[\u00a8\u00b4\u00b8\u02c6\u02da\u02dc](?=[A-Za-z])")


def fold(text) -> str:
    """NFKD, drop combining marks, casefold."""
    decomposed = unicodedata.normalize("NFKD", str(text or ""))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.casefold()


def _fold_words(text) -> str:
    decomposed = unicodedata.normalize("NFKD", _SPACING_DIACRITICS_RE.sub("", text or ""))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def cjk_bigrams(text) -> set:
    """Overlapping 2-grams of every CJK run in *text* (folded first)."""
    folded = _fold_words(str(text or ""))
    grams: set = set()
    for run in _CJK_RUN_RE.findall(folded):
        for index in range(len(run) - 1):
            grams.add(run[index:index + 2])
    return grams


def title_tokens(title) -> set:
    """Significant tokens: Latin words, plus overlapping CJK bigrams."""
    folded = fold(_MARKUP_RE.sub(" ", str(title or ""))).replace("_", " ")
    tokens: set = cjk_bigrams(folded)
    for word in _LATIN_WORD_RE.findall(folded):
        if len(word) >= 2 and word not in _STOPWORDS:
            tokens.add(word)
    return tokens


def title_similarity(left, right) -> float | None:
    """Shared significant tokens over the *larger* set; ``None`` if impossible."""
    mine, theirs = title_tokens(left), title_tokens(right)
    if not mine or not theirs:
        return None
    return round(len(mine & theirs) / max(len(mine), len(theirs)), 4)


def _words(text) -> list:
    return [w for w in re.split(r"[^0-9a-z\u4e00-\u9fff]+", _fold_words(text or "")) if w]


def word_title_similarity(left, right) -> float:
    """Folded word-set containment over the larger set; ``0.0`` when empty."""
    a, b = _words(left or ""), _words(right or "")
    if not a or not b:
        return 0.0
    left_set, right_set = set(a), set(b)
    overlap = len(left_set & right_set)
    return overlap / max(len(left_set), len(right_set))


# --------------------------------------------------------------------------- #
# DOFE title similarity (difflib character ratio + token Dice)
# --------------------------------------------------------------------------- #

_GREEK_NAMES = {
    'α': 'alpha', 'β': 'beta', 'γ': 'gamma', 'δ': 'delta', 'ε': 'epsilon',
    'ζ': 'zeta', 'η': 'eta', 'θ': 'theta', 'ι': 'iota', 'κ': 'kappa',
    'λ': 'lambda', 'μ': 'mu', 'ν': 'nu', 'ξ': 'xi', 'ο': 'omicron',
    'π': 'pi', 'ρ': 'rho', 'σ': 'sigma', 'ς': 'sigma', 'τ': 'tau',
    'υ': 'upsilon', 'φ': 'phi', 'χ': 'chi', 'ψ': 'psi', 'ω': 'omega',
}
_DASH_VARIANTS = re.compile(r'[\u2010-\u2015\u2212\u00ad\ue000-\uf8ff]+')


def _dofe_norm(s: str) -> str:
    text = unicodedata.normalize('NFKD', str(s or '')).casefold()
    text = _DASH_VARIANTS.sub(' ', text)
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    text = ''.join(_GREEK_NAMES.get(ch, ch) for ch in text)
    return re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9]+', ' ', text)).strip()


def dofe_title_similarity(a: str, b: str) -> float:
    """0.0-1.0 title agreement identical to ``DOFE_v6.title_similarity``."""
    a, b = _dofe_norm(a), _dofe_norm(b)
    if not a or not b:
        return 0.0
    char = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    at, bt = set(a.split()), set(b.split())
    token = 2 * len(at & bt) / (len(at) + len(bt))
    return 0.55 * char + 0.45 * token


# --------------------------------------------------------------------------- #
# Year extraction
# --------------------------------------------------------------------------- #

def extract_year(value, *, pattern=None, group: int = 0,
                 min_year: int | None = None, max_year: int | None = None) -> int | None:
    """First year match in *value* (or an int passed through) within bounds.

    ``value`` may be an ``int`` (non-bool) — used by row/manifest readers where
    the year is already typed. Strings are searched with ``pattern`` (compiled
    or source); ``group`` defaults to the whole match.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        year = value
    else:
        if pattern is None:
            return None
        match = re.search(pattern, str(value or ""))
        if not match:
            return None
        year = int(match.group(group))
    if min_year is not None and year < min_year:
        return None
    if max_year is not None and year > max_year:
        return None
    return year


# --------------------------------------------------------------------------- #
# Timestamps
# --------------------------------------------------------------------------- #

def utc_now_iso() -> str:
    """Second-precision UTC timestamp, ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


__all__ = [
    "cjk_bigrams",
    "dofe_title_similarity",
    "extract_year",
    "fold",
    "has_cjk",
    "title_similarity",
    "title_tokens",
    "utc_now_iso",
    "word_title_similarity",
]
