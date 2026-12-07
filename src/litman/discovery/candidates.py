"""``lm.candidates.v1`` — the agent → Litman hand-off (V3.2 Wave 16).

An agent that researched a topic writes a small JSON file; this module is the one
reader of it. Three boundaries keep the hand-off honest:

* **Nothing is invented.** A candidate is only usable when the agent read a live
  response. We cannot verify that here — what we *can* do is refuse the two shapes
  that silently poison a library: a DOI that is not a DOI, and an item with no
  identity at all. Both are dropped and reported, never "repaired".
* **One identity per work.** A Chinese paper with no DOI is normal, so the key is
  the same one :meth:`litman.db.database.Database.upsert_work` uses: DOI →
  strong external id (``cstr:``/``cnki:``/…) → title+author+year fingerprint.
  Duplicates by that key collapse, first occurrence wins.
* **Import is metadata-only.** Writing ``works`` rows and a ``CANDIDATE_IMPORT``
  job is the whole effect. No file is moved, no SUCCESS is written: archiving stays
  the exclusive job of :func:`litman.archive.archive_verified` (ADR-0002/0003).
"""

from __future__ import annotations

import json
from pathlib import Path

from ..adoption.extract import _valid_doi
from ..db.database import (
    EXTERNAL_ID_NAMESPACES, compute_work_fingerprint, is_work_key,
)
from ..discovery.bib_record import extract_first_author_family
from ..archive.zh_pinyin import has_cjk

#: The one schema string the agent-side skill and this reader agree on. Changing it
#: is a breaking change for every skill copy already on a user's disk.
CANDIDATES_SCHEMA = "lm.candidates.v1"

#: Where the desktop app points ``LITMAN_DISCOVERY_DIR`` by default.
STAGING_DISCOVERY_DIRNAME = "staging_discovery"

#: The name the skill is told to write. ``find_latest_candidates`` accepts others.
DEFAULT_CANDIDATES_FILENAME = "candidates.json"

KINDS = ("ARTICLE", "BOOK", "CHAPTER")

#: ``external_ids`` keys the importer understands, most specific first. ``article_no``
#: is deliberately absent: it is a printing artifact, not a cross-database key.
PROMOTED_EXTERNAL_KEYS = ("cstr", "cnki_id", "wanfang_id", "vip_id", "arxiv", "pmid")

#: A year outside this window is a typo (``1202``, ``20244``), not a paper.
MIN_YEAR = 1800
MAX_YEAR = 2100

#: Stored verbatim in ``bib_json`` so a reviewer can see where a row came from.
DISCOVERY_SOURCE = "agent_candidates"


class CandidateError(RuntimeError):
    """A candidates file this build refuses to import, with a stable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------- #
# normalisation helpers
# --------------------------------------------------------------------------- #
def _text(value) -> str:
    return str(value if value is not None else "").strip()


def _clean_authors(raw) -> list:
    """Authors as a list of non-empty strings.

    The skill may hand over a list (``["Jane Smith", "Wei Zhang"]``) or the single
    string an LLM naturally writes (``"Jane Smith; Wei Zhang"`` / ``"张三；李四"``).
    Semicolons win over commas when both are present, because ``Smith, Jane`` is a
    single name written in the other order. The full-width ``；`` / ``，`` matter:
    a Chinese author line is almost never typed with ASCII punctuation.
    """
    if isinstance(raw, (list, tuple)):
        return [_text(item) for item in raw if _text(item)]
    text = _text(raw)
    if not text:
        return []
    for separator in (";", "；", "，", ","):
        if separator in text:
            return [item.strip() for item in text.split(separator) if item.strip()]
    return [text]


def _clean_year(raw) -> int | None:
    """An int in :data:`MIN_YEAR`–:data:`MAX_YEAR`, or ``None``.

    Strings are accepted when they are pure digits (``"2024"``); ``"2024a"`` and
    ``20240`` are dropped rather than truncated into a plausible year.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        year = raw
    elif isinstance(raw, float) and raw.is_integer():
        year = int(raw)
    else:
        text = _text(raw)
        if not text.isdigit():
            return None
        year = int(text)
    return year if MIN_YEAR <= year <= MAX_YEAR else None


def _safe_url(raw) -> str:
    """``http(s)://`` only; everything else collapses to an empty string.

    ``javascript:`` / ``data:`` / ``file:`` in a manifest would later be rendered as
    a link or handed to an opener, so they are dropped at the border, quietly — a
    missing landing page is harmless, an active one is not.
    """
    text = _text(raw)
    lowered = text.casefold()
    if lowered.startswith(("http://", "https://")):
        return text
    return ""


def _clean_external_ids(raw: dict, item: dict) -> dict:
    """Merged, normalised external ids: nested object first, top-level keys fill in.

    The skill is told to nest them, but an LLM often writes ``"cnki_id": "…"`` at the
    top level instead. Both are accepted; the nested value wins on conflict.
    """
    merged: dict = {}
    for source in (raw if isinstance(raw, dict) else {}, item):
        for key in PROMOTED_EXTERNAL_KEYS:
            value = _text(source.get(key))
            if value and not merged.get(key):
                merged[key] = value
    return merged


def _clean_kind(raw) -> str:
    kind = _text(raw).upper()
    return kind if kind in KINDS else "ARTICLE"


def _first_author_family(raw, authors: list) -> str | None:
    """Explicit field wins; otherwise derive it, never invent it.

    ``extract_first_author_family`` already keeps a full CJK name (``张三``) and
    takes the Latin family name (``Smith, Jane`` → ``Smith``), so both scripts go
    through one function.
    """
    explicit = _text(raw)
    if explicit:
        return explicit
    if not authors:
        return None
    return extract_first_author_family(authors[0]) or None


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #
def _work_key(item: dict) -> str | None:
    """The identity :meth:`Database.upsert_work` will use for this item."""
    doi = _text(item.get("doi"))
    if doi and not is_work_key(doi):
        return doi.casefold()
    for column, namespace in EXTERNAL_ID_NAMESPACES.items():
        value = _text((item.get("external_ids") or {}).get(column))
        if value:
            return "%s:%s" % (namespace, value)
    return compute_work_fingerprint(title=item.get("title"),
                                    first_author_family=item.get("first_author_family"),
                                    year=item.get("year"))


def _clean_item(raw, index: int, skipped: list) -> dict | None:
    """One raw item → a candidate dict, or ``None`` (with a reason in ``skipped``)."""
    if not isinstance(raw, dict):
        skipped.append({"index": index, "reason": "E_ITEM_NOT_OBJECT",
                        "detail": "item is %s" % type(raw).__name__})
        return None

    title = _text(raw.get("title"))
    authors = _clean_authors(raw.get("authors") or raw.get("author"))
    doi_raw = _text(raw.get("doi"))
    doi = _valid_doi(doi_raw) if doi_raw else None
    if doi_raw and doi is None:
        # Truncated / SICI-mangled / not-a-DOI: keep the item, drop the number.
        skipped.append({"index": index, "reason": "E_DOI_DROPPED",
                        "detail": doi_raw[:255]})

    external_ids = _clean_external_ids(raw.get("external_ids"), raw)
    if not title and not doi and not external_ids:
        skipped.append({"index": index, "reason": "E_NO_IDENTITY",
                        "detail": "item has no title, no DOI and no external id"})
        return None

    year = _clean_year(raw.get("year"))
    kind = _clean_kind(raw.get("kind"))
    language = _text(raw.get("language")).casefold()
    if language not in ("zh", "en"):
        language = "zh" if has_cjk(title) else "en"

    landing_url = _safe_url(raw.get("landing_url")) or _safe_url(raw.get("cnki_url"))
    if doi and not landing_url:
        landing_url = "https://doi.org/%s" % doi

    item = {
        "index": index,
        "doi": doi,
        "title": title or None,
        "authors": authors,
        "first_author_family": _first_author_family(
            raw.get("first_author_family") or raw.get("author_family"), authors),
        "year": year,
        "journal": _text(raw.get("journal") or raw.get("venue")) or None,
        "abstract": _text(raw.get("abstract")) or None,
        "language": language,
        "kind": kind,
        "external_ids": external_ids,
        "landing_url": landing_url or None,
        "notes": _text(raw.get("notes")) or None,
        "work_key": None,
    }
    item["work_key"] = _work_key(item)
    return item


def parse_candidates_payload(raw) -> dict:
    """Validate and normalise an ``lm.candidates.v1`` payload.

    Raises :class:`CandidateError` only for **structural** problems (wrong schema,
    ``items`` not a list) — a payload whose items are all junk still parses, with
    everything listed under ``skipped``. Refusing the whole file for one bad row
    would throw away 20 good ones.
    """
    if not isinstance(raw, dict):
        raise CandidateError("E_CANDIDATES_SCHEMA",
                             "payload must be a JSON object, got %s" % type(raw).__name__)
    schema = _text(raw.get("schema"))
    if schema != CANDIDATES_SCHEMA:
        raise CandidateError("E_CANDIDATES_SCHEMA",
                             "expected %s, got %r" % (CANDIDATES_SCHEMA, schema))
    raw_items = raw.get("items")
    if not isinstance(raw_items, list):
        raise CandidateError("E_CANDIDATES_ITEMS",
                             "items must be a list, got %s" % type(raw_items).__name__)

    skipped: list = []
    items: list = []
    seen: dict = {}
    for index, entry in enumerate(raw_items):
        item = _clean_item(entry, index, skipped)
        if item is None:
            continue
        key = item.get("work_key")
        if key:
            if key in seen:
                skipped.append({"index": index, "reason": "E_DUPLICATE",
                                "detail": "%s (first at index %d)" % (key, seen[key])})
                continue
            seen[key] = index
        items.append(item)

    return {
        "schema": CANDIDATES_SCHEMA,
        "topic": _text(raw.get("topic")),
        "generated_at": _text(raw.get("generated_at")),
        "total": len(items),
        "with_doi": sum(1 for item in items if item["doi"]),
        "without_doi": sum(1 for item in items if not item["doi"]),
        "zh_count": sum(1 for item in items if item["language"] == "zh"),
        "en_count": sum(1 for item in items if item["language"] == "en"),
        "items": items,
        "skipped": skipped,
    }


def load_candidates_file(path) -> dict:
    """Read one UTF-8 JSON file (BOM tolerated) and parse it.

    ``utf-8-sig`` matters in practice: an LLM writing a file on Windows happily
    prefixes a BOM, and ``json.loads`` refuses the resulting ``\\ufeff{``.
    """
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise CandidateError("E_CANDIDATES_FILE", str(exc)) from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise CandidateError("E_CANDIDATES_JSON", str(exc)) from exc
    return parse_candidates_payload(payload)


def find_latest_candidates(portable_root) -> Path | None:
    """The file the GUI should offer, or ``None``.

    ``candidates.json`` is checked first (that is the documented name). Only if it
    is absent do we look at other ``*.json`` files in the staging directory, newest
    first, and accept one only when it really carries our schema — a random JSON
    dropped there must not become an import source.
    """
    root = Path(portable_root)
    staging = root / STAGING_DISCOVERY_DIRNAME
    if not staging.is_dir():
        return None
    preferred = staging / DEFAULT_CANDIDATES_FILENAME
    if preferred.is_file():
        return preferred
    try:
        candidates = sorted((path for path in staging.glob("*.json") if path.is_file()),
                            key=lambda path: path.stat().st_mtime_ns, reverse=True)
    except OSError:
        return None
    for path in candidates:
        try:
            with path.open("r", encoding="utf-8-sig") as stream:
                head = json.load(stream)
        except (OSError, ValueError):
            continue
        if isinstance(head, dict) and _text(head.get("schema")) == CANDIDATES_SCHEMA:
            return path
    return None


# --------------------------------------------------------------------------- #
# hand-off shapes
# --------------------------------------------------------------------------- #
def to_bib_records(parsed: dict) -> list:
    """Candidates → the record dicts ``DiscoverPage`` already knows how to render.

    Same shape as a Stage-1 ``BibRecord`` so the GUI can drop them straight into
    the results table and let the user queue them without a second parser. They are
    ``confirmed`` because every field came from a live response, and ``DIRECT`` tier
    because the agent resolved the identity itself — both are claims about
    provenance, not guesses about availability.
    """
    records = []
    for item in parsed.get("items") or []:
        records.append({
            "doi": item.get("doi") or None,
            "title": item.get("title") or "",
            "authors": list(item.get("authors") or []),
            "first_author_family": item.get("first_author_family") or None,
            "year": item.get("year"),
            "kind": item.get("kind") or "ARTICLE",
            "journal": item.get("journal") or "",
            "abstract": item.get("abstract") or "",
            "language": item.get("language") or "",
            "external_ids": dict(item.get("external_ids") or {}),
            "landing_url": item.get("landing_url") or "",
            "work_key": item.get("work_key") or "",
            "confirmation_status": "confirmed",
            "tier": "DIRECT",
            "discovery_source": DISCOVERY_SOURCE,
        })
    return records


def import_candidates_into_db(db, source, library_id: str, *,
                              create_job: bool = True) -> dict:
    """Persist candidates as works (+ optionally a download job).

    ``source`` may be a path to the JSON, an already-parsed payload (anything with
    ``schema`` + ``items``) or the raw file content. The library must already exist:
    registering a library is a deliberate user action, never a side effect of an
    import.

    Only metadata is written. No file operation, no ``SUCCESS``: the job exists so
    ``export --format unresolved`` can hand both DOI and non-DOI Chinese items to the
    Stage-3 browser.
    """
    if db.get_library(library_id) is None:
        raise CandidateError("E_LIBRARY_MISSING", library_id)

    parsed = _coerce_payload(source)
    items = parsed["items"]

    work_ids: list = []
    for item in items:
        bib = {
            "authors": list(item.get("authors") or []),
            "journal": item.get("journal") or "",
            "landing_url": item.get("landing_url") or "",
            "discovery_source": DISCOVERY_SOURCE,
            "notes": item.get("notes") or "",
        }
        work_ids.append(db.upsert_work(
            doi=item.get("doi"),
            kind=item.get("kind") or "ARTICLE",
            title=item.get("title"),
            first_author_family=item.get("first_author_family"),
            year=item.get("year"),
            external_ids=item.get("external_ids") or None,
            abstract=item.get("abstract"),
            language=item.get("language"),
            bib=bib,
        ))

    job_id = None
    if create_job and items:
        job_id = db.create_job(library_id, "CANDIDATE_IMPORT", "QUEUED")
        for item in items:
            key = _text(item.get("work_key"))
            if not key:
                continue
            try:
                db.add_job_item(job_id, key, DISCOVERY_SOURCE)
            except Exception as exc:  # noqa: BLE001 - one bad key must not kill the batch
                if getattr(exc, "code", "") != "E_JOB_ITEM_DUPLICATE":
                    raise

    return {
        "ok": True,
        "library_id": library_id,
        "job_id": job_id,
        "imported": len(items),
        "with_doi": parsed["with_doi"],
        "without_doi": parsed["without_doi"],
        "zh_count": parsed["zh_count"],
        "en_count": parsed["en_count"],
        "skipped": len(parsed["skipped"]),
        "work_ids": work_ids,
        "records": to_bib_records(parsed),
        "topic": parsed.get("topic") or "",
        "schema": parsed["schema"],
    }


def _coerce_payload(source) -> dict:
    """Path / raw payload / parsed payload → parsed payload."""
    if isinstance(source, (str, Path)):
        return load_candidates_file(source)
    if not isinstance(source, dict):
        raise CandidateError("E_CANDIDATES_SCHEMA",
                             "source must be a path or a JSON object, got %s"
                             % type(source).__name__)
    # A parsed payload already has the derived counters; a raw file does not.
    if "items" in source and "skipped" in source and "with_doi" in source:
        return source
    return parse_candidates_payload(source)
