"""The only door into ``DOFE_v6`` for the rest of the application.

``DOFE_v6`` is a 2,925-line reference resolver with 94 heuristic helpers, and
the four modules outside ``litman.discovery`` touched it through eleven of them
plus three names. That is a wide, unlabelled coupling: nothing said which of the
94 were a contract and which were internals, so every import could silently
start depending on something that was never meant to be stable.

This facade is that contract. It contains **no behaviour** — every function is a
thin typed forward to the same function in ``DOFE_v6``, called at call time so
that ``mock.patch.object(dofe_facade, "resolve")`` keeps working exactly as
patching the module did. ``DOFE_v6`` itself is untouched: it is still the
implementation, still importable directly by its own tests, and still the place
a new heuristic gets added.

Adding a name here is a decision, not a convenience. If a caller needs something
that is not below, add it deliberately — and add it with a type annotation, so
the next reader knows the shape it is relying on.
"""

from __future__ import annotations

from .. import text_utils as _text_utils
from . import DOFE_v6

#: ``10.NNNN/suffix`` as it appears in running text. Exposed because callers
#: walk a page of extracted text with ``finditer`` and then tidy each hit.
DOI_RE = DOFE_v6.DOI_RE

#: A parsed bibliography entry and one resolution attempt's outcome. Aliased,
#: not subclassed, so ``isinstance`` against the real class still holds.
Reference = DOFE_v6.Reference
Result = DOFE_v6.Result


def tidy_doi(doi: str) -> str:
    """Strip the punctuation a PDF line break leaves behind (``10.1/x.``)."""
    return DOFE_v6.tidy_doi(doi)


def is_doi(value: str) -> bool:
    """True when ``value`` is a whole DOI, not merely one embedded in a string."""
    return DOFE_v6.is_doi(value)


def extract_dois(text: str) -> list[str]:
    """Every DOI in ``text``, de-duplicated and in reading order."""
    return DOFE_v6.extract_dois(text)


def with_arxiv_dois(dois, text: str, limit: int = 3) -> list[str]:
    """Fold arXiv identifiers found in ``text`` in as their DataCite DOIs."""
    return DOFE_v6.with_arxiv_dois(dois, text, limit=limit)


def split_reference_entries(
        text: str, style: str = "auto") -> tuple[list[tuple[str, str]], list[str], str]:
    """Cut a free-text bibliography into ``[(number, raw), ...]`` plus warnings."""
    return DOFE_v6.split_reference_entries(text, style)


def parse_references(text: str, style: str = "auto") -> list[Reference]:
    """The whole pipeline in one call: split, then parse each entry."""
    return DOFE_v6.parse_references(text, style)


def make_reference(number: str, raw: str) -> Reference:
    """Parse one entry's text into a :class:`Reference`."""
    return DOFE_v6.make_reference(number, raw)


def title_similarity(a: str, b: str) -> float:
    """0.0-1.0 title agreement, tolerant of punctuation and word order."""
    return _text_utils.dofe_title_similarity(a, b)


def has_bib_locator(ref: Reference) -> bool:
    """True when the entry carries author + journal + volume/page + year."""
    return DOFE_v6.has_bib_locator(ref)


def client_for(email: str, delay: float, timeout: float, cache,
               max_mib: int = 50, ttl_days: int = 30,
               proxy_url: str | None = None):
    """One cached ``ApiClient`` per configuration; ``email`` never leaves memory."""
    return DOFE_v6.client_for(email, delay, timeout, cache, max_mib, ttl_days,
                              proxy_url=proxy_url)


def resolve(ref: Reference, client, use_datacite: bool = True,
            candidate_callback=None, use_europepmc: bool = True,
            use_openalex: bool = True) -> Result:
    """Resolve one reference. Pure HTTP + arithmetic: safe on a worker thread."""
    return DOFE_v6.resolve(ref, client, use_datacite,
                           candidate_callback, use_europepmc, use_openalex)


__all__ = [
    "DOI_RE", "Reference", "Result",
    "tidy_doi", "is_doi", "extract_dois", "with_arxiv_dois",
    "split_reference_entries", "parse_references", "make_reference",
    "title_similarity", "has_bib_locator", "client_for", "resolve",
]
