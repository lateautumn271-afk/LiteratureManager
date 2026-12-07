"""Phase B — optional online completion, strictly behind a confidence gate.

Two independent switches:

* **B1** fills in journal / volume / pages / authors for works that already have a
  DOI, using OpenAlex's 50-DOI batch filter. Anything that comes back is *merged*
  into ``bib_json``; nothing that is already known is erased.
* **B2** tries to find a DOI for works that have none. A candidate is only
  accepted when the normalised title similarity is ≥ 0.90, the year differs by at
  most one, and — when the local record has an author — the first-author family
  matches. Anything weaker stays ``doi = NULL`` and is written to the review list.
  A wrong DOI is worse than no DOI (ADR-0002).

The HTTP client is injectable (``client.get(url) -> (status, payload)``) so the
whole module is testable offline; the default client is ``urllib`` with a polite
delay and never logs a key or an e-mail.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from ..discovery import dofe_facade as dofe
from ..discovery.bib_record import extract_first_author_family, normalize_doi

OPENALEX_WORKS = "https://api.openalex.org/works"
CROSSREF_WORKS = "https://api.crossref.org/works"
BATCH_SIZE = 50
TITLE_SIMILARITY_THRESHOLD = 0.90
USER_AGENT = "LiteratureManager/3.1 (in-place adoption; +https://github.com/lateautumn271-afk/LiteratureManager)"

_GENERIC_TITLE_RE = re.compile(
    r"^(?:discussion|index|masthead|erratum|corrigendum|editorial|preface|"
    r"front\s+matter|back\s+matter|contents|table\s+of\s+contents|cover|"
    r"introduction|conclusion|appendix|references)$",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _bib_of(row) -> dict:
    try:
        parsed = json.loads(row["bib_json"] or "{}")
    except (TypeError, ValueError, KeyError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass
class UrllibJsonClient:
    """Minimal JSON GET client: loopback-free, key-free in logs, proxy-aware."""

    timeout: float = 20.0
    proxy_url: str | None = None
    user_agent: str = USER_AGENT

    def _opener(self):
        handlers = []
        if self.proxy_url:
            handlers.append(urllib.request.ProxyHandler(
                {"http": self.proxy_url, "https": self.proxy_url}))
        return urllib.request.build_opener(*handlers)

    def get(self, url: str) -> tuple[int, dict]:
        request = urllib.request.Request(url, headers={
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        })
        try:
            with self._opener().open(request, timeout=self.timeout) as response:
                body = response.read()
                status = int(getattr(response, "status", 200))
        except urllib.error.HTTPError as exc:
            return int(exc.code), {}
        except (urllib.error.URLError, OSError, ValueError):
            return 0, {}
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except ValueError:
            return status, {}
        return status, payload if isinstance(payload, dict) else {}


def _mailto() -> str | None:
    for key in ("UNPAYWALL_EMAIL", "OPENALEX_EMAIL", "CROSSREF_MAILTO"):
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    return None


def _with_identity_params(url: str, *, openalex: bool = True) -> str:
    """Add ``mailto`` — and the OpenAlex key *only* to OpenAlex.

    The key must never travel to Crossref: leaking a credential to a third party
    is worse than a missing field. Neither value is ever logged or echoed back.
    """
    params = []
    mail = _mailto()
    if mail:
        params.append(("mailto", mail))
    key = (os.environ.get("OPENALEX_API_KEY") or "").strip() if openalex else ""
    if key:
        params.append(("api_key", key))
    if not params:
        return url
    separator = "&" if "?" in url else "?"
    return url + separator + urllib.parse.urlencode(params)


def _kind_of(value: str | None) -> str:
    text = str(value or "").casefold()
    if text in ("book", "monograph"):
        return "BOOK"
    if "chapter" in text:
        return "CHAPTER"
    return "ARTICLE"


def _merge_work(db, *, doi: str, title, family, year, kind, bib) -> None:
    db.upsert_work(doi=doi, kind=kind or "ARTICLE", title=title,
                   first_author_family=family, year=year, bib=bib)


def _mark_bib(db, work_id: int, key: str, value) -> None:
    stamp = _utc_now()
    with db.tx() as conn:
        row = conn.execute("SELECT bib_json FROM works WHERE id = ?", (work_id,)).fetchone()
        if row is None:
            return
        bib = _bib_of(row)
        bib[key] = value
        conn.execute("UPDATE works SET bib_json = ?, updated_at = ? WHERE id = ?",
                     (json.dumps(bib, ensure_ascii=False, sort_keys=True), stamp, work_id))


def _mark_mismatch(db, work_id: int, verdict) -> None:
    """Record a refused merge so the review/inspection pass can find it later.

    The work keeps the title, first author and year it already had — the whole
    point is that the incoming bibliography is not allowed to overwrite them.
    """
    _mark_bib(db, work_id, "adopt_metadata_mismatch", True)
    _mark_bib(db, work_id, "adopt_metadata_mismatch_detail", verdict.detail())


# --------------------------------------------------------------------------- #
# B1 — bibliography completion for known DOIs
# --------------------------------------------------------------------------- #


def _openalex_batch_url(dois: list[str]) -> str:
    """OpenAlex OR filter: ``doi:<a>|<b>`` — the prefix appears **once** only.

    ``doi:a|doi:b`` is answered with HTTP 400 ("invalid filter"), which is what
    Wave 5 shipped and what a live 15k-PDF run exposed. Every DOI in ``dois``
    must already be free of ``|`` and ``,`` (see :func:`_filter_safe`), because
    those two characters are the filter's own separators.
    """
    filter_value = "doi:" + "|".join("https://doi.org/%s" % doi for doi in dois)
    query = urllib.parse.urlencode({
        "filter": filter_value,
        "per-page": str(min(BATCH_SIZE, len(dois))),
        "select": "doi,title,publication_year,type,primary_location,biblio,authorships",
    }, safe=":|/")
    return _with_identity_params("%s?%s" % (OPENALEX_WORKS, query))


def _openalex_single_url(doi: str) -> str:
    """Direct lookup for a DOI that cannot live inside a ``|``-joined filter."""
    quoted = urllib.parse.quote("https://doi.org/%s" % doi, safe=":/")
    return _with_identity_params("%s/%s" % (OPENALEX_WORKS, quoted))


def _filter_safe(doi: str) -> bool:
    return bool(doi) and "," not in doi and "|" not in doi


#: Statuses that mean "the request failed, the answer is unknown" — never "the
#: work does not exist". Marking those as ``not_found`` is what poisoned
#: thousands of rows during the live run.
TRANSIENT_STATUSES = frozenset({0, 429, 500, 502, 503, 504})


def _get_with_retry(client, url: str, *, attempts: int = 3,
                    polite_delay: float = 0.2) -> tuple:
    """Two retries with linear backoff; ``polite_delay=0`` stays instant for tests."""
    status, payload = 0, {}
    for attempt in range(max(1, attempts)):
        try:
            status, payload = client.get(url)
        except Exception:  # noqa: BLE001 - a broken transport is a transient failure
            status, payload = 0, {}
        if status not in TRANSIENT_STATUSES or attempt >= attempts - 1:
            break
        if polite_delay:
            time.sleep(polite_delay * (attempt + 1))
    return status, payload


def _bib_from_openalex(item: dict) -> dict:
    bib: dict = {}
    source = ((item.get("primary_location") or {}).get("source") or {}).get("display_name")
    if source:
        bib["journal"] = source
    biblio = item.get("biblio") or {}
    if biblio.get("volume"):
        bib["volume"] = str(biblio["volume"])
    first, last = biblio.get("first_page"), biblio.get("last_page")
    if first and last and str(last) != str(first):
        bib["pages"] = "%s-%s" % (first, last)
    elif first:
        bib["pages"] = str(first)
    authors = []
    for authorship in item.get("authorships") or []:
        name = ((authorship or {}).get("author") or {}).get("display_name")
        if name:
            authors.append(str(name))
    if authors:
        bib["authors"] = authors
    return bib


def enrich_doi_bibliography(db, library_id: str, *, client=None,
                            cancel_event=None, on_progress: Callable | None = None,
                            polite_delay: float = 0.2, limit: int | None = None) -> dict:
    """Fill in missing bibliographic fields for works that already carry a DOI."""
    from ..archive import metadata_guard

    client = client or UrllibJsonClient()
    rows = db._conn.execute(
        "SELECT w.id, w.doi, w.title, w.first_author_family, w.kind, w.bib_json,"
        " (SELECT f.rel_path FROM work_files wf2 JOIN files f ON f.id = wf2.file_id"
        "   WHERE wf2.work_id = w.id AND wf2.library_id = ?"
        "   ORDER BY wf2.is_primary DESC, wf2.id LIMIT 1) AS rel_path"
        " FROM works w JOIN work_files wf ON wf.work_id = w.id"
        " WHERE wf.library_id = ? AND w.doi IS NOT NULL"
        " GROUP BY w.id ORDER BY w.id",
        (library_id, library_id)).fetchall()

    pending = []
    for row in rows:
        bib = _bib_of(row)
        flag = bib.get("adopt_bib_enriched")
        if flag is True or flag == "not_found":
            continue
        if bib.get("journal") and bib.get("authors"):
            continue
        pending.append(row)
    if limit is not None:
        pending = pending[:max(0, int(limit))]

    enriched = 0
    not_found = 0
    mismatched = 0
    transient_errors = 0
    total = len(pending)
    for start in range(0, total, BATCH_SIZE):
        if cancel_event is not None and cancel_event.is_set():
            break
        batch = pending[start:start + BATCH_SIZE]
        dois = [(normalize_doi(row["doi"]) or "") for row in batch]
        dois = [doi for doi in dois if doi]
        if not dois:
            continue
        safe_dois = [doi for doi in dois if _filter_safe(doi)]
        unsafe_dois = [doi for doi in dois if not _filter_safe(doi)]
        found: dict = {}
        status = 200
        if safe_dois:
            status, payload = _get_with_retry(
                client, _openalex_batch_url(safe_dois), polite_delay=polite_delay)
            if status == 200 and isinstance(payload, dict):
                for item in payload.get("results") or []:
                    key = normalize_doi((item or {}).get("doi"))
                    if key:
                        found[key] = item
        for doi in unsafe_dois:
            single_status, single = _get_with_retry(
                client, _openalex_single_url(doi), polite_delay=polite_delay)
            if single_status != 200:
                status = single_status
                continue
            key = normalize_doi((single or {}).get("doi")) if isinstance(single, dict) else None
            if key:
                found[key] = single
        if status != 200:
            # A transport/HTTP failure is *not* evidence that the work is missing.
            # Leave every row in this batch pending and let the next run ask again.
            transient_errors += 1
            if polite_delay:
                time.sleep(polite_delay)
            continue
        for row in batch:
            key = normalize_doi(row["doi"]) or ""
            item = found.get(key)
            if item is None:
                _mark_bib(db, int(row["id"]), "adopt_bib_enriched", "not_found")
                not_found += 1
                continue
            bib = _bib_from_openalex(item)
            family = None
            authors = bib.get("authors") or []
            if authors:
                family = extract_first_author_family(authors)
            # Stage A of the DOI guard: the DOI may have been lifted out of a
            # reference list, so OpenAlex is describing *another* paper. When the
            # file's own name and the incoming record disagree about both the
            # surname and the title, the merge is refused and the work is flagged
            # instead of being silently re-labelled.
            verdict = metadata_guard.check(
                metadata_guard.from_filename(row["rel_path"] or ""),
                metadata_guard.Record(author=family, year=item.get("publication_year"),
                                      title=item.get("title")))
            if verdict.mismatch:
                _mark_mismatch(db, int(row["id"]), verdict)
                mismatched += 1
                continue
            bib["adopt_bib_enriched"] = True
            _merge_work(db, doi=key,
                        title=(item.get("title") or row["title"]),
                        family=(row["first_author_family"] or family),
                        year=item.get("publication_year"),
                        kind=_kind_of(item.get("type")) if item.get("type") else row["kind"],
                        bib=bib)
            enriched += 1
        if on_progress is not None:
            try:
                on_progress({"phase": "B1", "enriched": enriched, "not_found": not_found,
                             "mismatched": mismatched, "total": total,
                             "processed": min(start + BATCH_SIZE, total),
                             "current_item": (batch[-1]["title"] or batch[-1]["doi"])})
            except Exception:  # noqa: BLE001
                pass
        if polite_delay and start + BATCH_SIZE < total:
            time.sleep(polite_delay)

    return {"enriched": enriched, "not_found": not_found, "total": total,
            "mismatched": mismatched, "transient_errors": transient_errors,
            "asked": len(pending), "cancelled": bool(cancel_event and cancel_event.is_set())}


# --------------------------------------------------------------------------- #
# B2 — DOI lookup for works that have none
# --------------------------------------------------------------------------- #


def _openalex_candidates(client, title: str, *, polite_delay: float = 0.2) -> tuple:
    query = urllib.parse.urlencode({"search": title, "per-page": "5",
                                    "select": "doi,title,publication_year,authorships"})
    status, payload = _get_with_retry(
        client, _with_identity_params("%s?%s" % (OPENALEX_WORKS, query)),
        polite_delay=polite_delay)
    if status != 200 or not isinstance(payload, dict):
        return [], status
    out = []
    for item in payload.get("results") or []:
        doi = normalize_doi((item or {}).get("doi"))
        if not doi or not (item.get("title") or ""):
            continue
        names = [((authorship or {}).get("author") or {}).get("display_name")
                 for authorship in item.get("authorships") or []]
        names = [str(name) for name in names if name]
        family = extract_first_author_family(names) if names else None
        out.append({"doi": doi, "title": item.get("title"),
                    "year": item.get("publication_year"),
                    "first_author_family": family, "source": "openalex"})
    return out, status


def _crossref_candidates(client, title: str, *, polite_delay: float = 0.2) -> tuple:
    query = urllib.parse.urlencode({"query.bibliographic": title, "rows": "5"})
    status, payload = _get_with_retry(
        client, _with_identity_params("%s?%s" % (CROSSREF_WORKS, query), openalex=False),
        polite_delay=polite_delay)
    if status != 200 or not isinstance(payload, dict):
        return [], status
    message = payload.get("message") or {}
    out = []
    for item in message.get("items") or []:
        titles = item.get("title") or []
        doi = normalize_doi(item.get("DOI"))
        if not doi or not titles:
            continue
        year = None
        for key in ("issued", "published", "published-print", "published-online"):
            parts = (item.get(key) or {}).get("date-parts") or []
            if parts and parts[0] and isinstance(parts[0][0], int):
                year = parts[0][0]
                break
        authors = item.get("author") or []
        family = extract_first_author_family(authors) if authors else None
        out.append({"doi": doi, "title": titles[0], "year": year,
                    "first_author_family": family, "source": "crossref"})
    return out, status


def _best_candidate(candidates: list, *, title: str, family: str | None,
                    year: int | None) -> tuple:
    best, best_score = None, 0.0
    for candidate in candidates:
        score = score_candidate(candidate, title=title, family=family, year=year)
        if score > best_score:
            best, best_score = candidate, score
    return best, best_score


def score_candidate(candidate: dict, *, title: str, family: str | None,
                    year: int | None) -> float:
    """Return the confidence score, or 0.0 when any hard gate fails."""
    similarity = dofe.title_similarity(candidate.get("title") or "", title or "")
    if similarity < TITLE_SIMILARITY_THRESHOLD:
        return 0.0
    if year is not None and candidate.get("year") is not None:
        if abs(int(candidate["year"]) - int(year)) > 1:
            return 0.0
    if family:
        other = (candidate.get("first_author_family") or "").strip().casefold()
        if not other or other != family.strip().casefold():
            return 0.0
    return round(similarity, 4)


def _migrate_work(db, source_id: int, target_id: int) -> None:
    """Move every link and evidence row, then drop the placeholder work row."""
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT file_id, library_id, is_primary, status FROM work_files"
            " WHERE work_id = ?", (source_id,)).fetchall()
        for row in rows:
            conn.execute(
                "INSERT OR IGNORE INTO work_files (work_id, file_id, library_id,"
                " is_primary, status) VALUES (?, ?, ?, ?, ?)",
                (target_id, row["file_id"], row["library_id"], row["is_primary"],
                 row["status"]))
        conn.execute("DELETE FROM work_files WHERE work_id = ?", (source_id,))
        conn.execute("UPDATE identity_evidence SET work_id = ? WHERE work_id = ?",
                     (target_id, source_id))
        conn.execute("DELETE FROM works WHERE id = ?", (source_id,))


def _link_evidence(db, work_id: int, doi: str, candidate: dict, score: float) -> None:
    stamp = _utc_now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO identity_evidence (work_id, method, evidence_json, created_at)"
            " VALUES (?, 'MATCHED_BY_DOI', ?, ?)",
            (work_id, json.dumps({
                "adopt_method": "adopt_online_verified",
                "source": candidate.get("source"),
                "doi": doi,
                "title": candidate.get("title"),
                "year": candidate.get("year"),
                "similarity": score,
            }, ensure_ascii=False, sort_keys=True, default=str), stamp))


def resolve_missing_dois(db, library_id: str, *, client=None, cancel_event=None,
                         on_progress: Callable | None = None,
                         polite_delay: float = 0.2,
                         limit: int | None = None) -> dict:
    """Look up DOIs for un-identified works; refuse anything below the gate."""
    client = client or UrllibJsonClient()
    rows = db._conn.execute(
        "SELECT DISTINCT w.id, w.title, w.first_author_family, w.kind, w.bib_json"
        " FROM works w JOIN work_files wf ON wf.work_id = w.id"
        " WHERE wf.library_id = ? AND w.doi IS NULL ORDER BY w.id",
        (library_id,)).fetchall()

    pending = []
    for row in rows:
        title = (row["title"] or "").strip()
        bib = _bib_of(row)
        if bib.get("adopt_doi_lookup") in ("not_found", "unverified", True):
            continue
        if len(title) < 12 or _GENERIC_TITLE_RE.match(title):
            continue
        pending.append(row)
    if limit is not None:
        pending = pending[:max(0, int(limit))]

    resolved = unverified = not_found = transient_errors = 0
    review: list[dict] = []
    total = len(pending)
    for index, row in enumerate(pending):
        if cancel_event is not None and cancel_event.is_set():
            break
        title = (row["title"] or "").strip()
        family = row["first_author_family"]
        bib = _bib_of(row)
        year = bib.get("year") if isinstance(bib.get("year"), int) else None

        openalex_hits, openalex_status = _openalex_candidates(
            client, title, polite_delay=polite_delay)
        best, best_score = _best_candidate(openalex_hits, title=title,
                                           family=family, year=year)
        # Wave 5.1: OpenAlex returning unrelated low-confidence hits is *not* a
        # reason to give up — Crossref often has the same work. Fall back
        # whenever no candidate passed the gate, not only when the list is empty.
        crossref_hits, crossref_status = [], 200
        if best is None:
            crossref_hits, crossref_status = _crossref_candidates(
                client, title, polite_delay=polite_delay)
            best, best_score = _best_candidate(crossref_hits, title=title,
                                               family=family, year=year)

        if best is None:
            if openalex_status != 200 or crossref_status != 200:
                # Unknown, not absent: leave the row pending for the next run.
                transient_errors += 1
                if polite_delay and index + 1 < total:
                    time.sleep(polite_delay)
                continue
            if openalex_hits or crossref_hits:
                unverified += 1
                _mark_bib(db, int(row["id"]), "adopt_doi_lookup", "unverified")
                invented = openalex_hits or crossref_hits
                review.append({"work_id": int(row["id"]), "title": title,
                               "proposed_doi": invented[0]["doi"],
                               "similarity": 0.0, "reason": "low_confidence"})
            else:
                not_found += 1
                _mark_bib(db, int(row["id"]), "adopt_doi_lookup", "not_found")
            if polite_delay and index + 1 < total:
                time.sleep(polite_delay)
            continue

        doi = best["doi"]
        existing = db.get_work_by_doi(doi)
        source_id = int(row["id"])
        if existing is not None and int(existing["id"]) != source_id:
            _merge_work(db, doi=doi, title=best.get("title") or title,
                        family=(family or best.get("first_author_family")),
                        year=best.get("year"), kind=row["kind"] or "ARTICLE",
                        bib={"adopt_doi_lookup": "verified"})
            _migrate_work(db, source_id, int(existing["id"]))
            _link_evidence(db, int(existing["id"]), doi, best, best_score)
        else:
            with db.tx() as conn:
                conn.execute("UPDATE works SET doi = ?, updated_at = ? WHERE id = ?",
                             (doi, _utc_now(), source_id))
            _merge_work(db, doi=doi, title=best.get("title") or title,
                        family=(family or best.get("first_author_family")),
                        year=best.get("year"), kind=row["kind"] or "ARTICLE",
                        bib={"adopt_doi_lookup": "verified"})
            _link_evidence(db, source_id, doi, best, best_score)
        resolved += 1

        if on_progress is not None:
            try:
                on_progress({"phase": "B2", "resolved": resolved,
                             "unverified": unverified, "not_found": not_found,
                             "total": total, "processed": index + 1,
                             "current_item": title})
            except Exception:  # noqa: BLE001
                pass
        if polite_delay and index + 1 < total:
            time.sleep(polite_delay)

    return {"resolved": resolved, "unverified": unverified, "not_found": not_found,
            "transient_errors": transient_errors,
            "total": total, "candidates": review,
            "cancelled": bool(cancel_event and cancel_event.is_set())}


__all__ = [
    "CROSSREF_WORKS",
    "OPENALEX_WORKS",
    "TITLE_SIMILARITY_THRESHOLD",
    "UrllibJsonClient",
    "enrich_doi_bibliography",
    "resolve_missing_dois",
    "score_candidate",
]
