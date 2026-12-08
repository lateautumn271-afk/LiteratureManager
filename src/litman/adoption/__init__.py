"""In-place adoption of an existing PDF library (V3.1 Wave 5).

``litman adopt`` indexes what is already on disk. It never moves, renames,
overwrites or deletes a user file: Phase A only reads bytes, and the single
write targets are ``litman.sqlite3`` plus one read-only health report under
``<portable_root>/reports/``.

Public surface:

* :func:`litman.adoption.run_adoption` — Phase A + optional Phase B, fully
  cancellable, with a progress callback the GUI polls.
* :func:`litman.adoption.adopt_library` — Phase A only.
* :func:`litman.adoption.enrich_doi_bibliography` / :func:`resolve_missing_dois`
  — Phase B, injectable HTTP client, offline-testable.
* :func:`litman.adoption.identify` / :func:`litman.adoption.probe_pdf` — the
  deterministic, read-only building blocks (also used by the tests).
"""

from __future__ import annotations

from .adopt import AdoptOptions, adopt_library, remove_library, run_adoption
from .enrich import (
    ProviderBreaker,
    QuotaState,
    enrich_doi_bibliography,
    resolve_missing_dois,
)
from .extract import (
    PROBE_VERSION,
    Identity,
    PdfProbe,
    identify,
    parse_filename_identity,
    probe_pdf,
)

__all__ = [
    "AdoptOptions",
    "Identity",
    "PdfProbe",
    "PROBE_VERSION",
    "ProviderBreaker",
    "QuotaState",
    "adopt_library",
    "enrich_doi_bibliography",
    "identify",
    "parse_filename_identity",
    "probe_pdf",
    "remove_library",
    "resolve_missing_dois",
    "run_adoption",
]
