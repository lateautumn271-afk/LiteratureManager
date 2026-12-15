"""Library registration, literature search, single-level browsing, file opening.

The read-only half of the V3.0-M3 surface, split out of ``library_api`` in
Wave 13. ``/works`` never hashes, validates or touches a file: it stats
``rel_path`` to answer "does this row still exist on disk", because the DB is
not allowed to claim what it cannot see.

**Opening a PDF is an authorisation check, not a convenience.** The requested
path must resolve inside the library's registered ``root_path``, must still be
a file and must end in ``.pdf``. The opener itself is injectable so offline
tests never launch a PDF reader.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Callable

from aiohttp import web

from ..db import DatabaseError
from . import db_access
from .library_shared import (
    DEFAULT_LIMIT,
    LIBRARY_ID_RE,
    MAX_LIMIT,
    MISSING_STAT_BUDGET_FILES,
    OPENER,
    PROBE_BUDGET_SECONDS,
    PROBE_MAX_PATHS,
    PROBE_SKIP_DIRS,
    ROOT,
    WORK_STATES,
    _int_or,
)
from .http_utils import (
    db_failure as _db_failure,
    db_status as _db_status,
    json_response as _json,
    read_json as _read_json,
    truthy as _truthy,
)

#: ``bib_json`` is written by ``_merge_bib`` and therefore always valid JSON, but
#: a hand-edited or legacy row must not make the list endpoint raise: every read
#: of the JSON is guarded by ``json_valid`` inside a CASE, which SQLite evaluates
#: lazily.
_YEAR_EXPR = (
    "CASE WHEN json_valid(w.bib_json)"
    " THEN CASE WHEN typeof(json_extract(w.bib_json, '$.year')) = 'integer'"
    "           THEN json_extract(w.bib_json, '$.year') ELSE 0 END"
    " ELSE 0 END")

_WORK_SEARCH = (
    "(LOWER(COALESCE(w.doi, '')) LIKE ? ESCAPE '\\'"
    " OR LOWER(COALESCE(w.title, '')) LIKE ? ESCAPE '\\'"
    " OR LOWER(COALESCE(w.first_author_family, '')) LIKE ? ESCAPE '\\'"
    " OR LOWER(COALESCE(CASE WHEN json_valid(w.bib_json)"
    "      THEN json_extract(w.bib_json, '$.journal') END, '')) LIKE ? ESCAPE '\\'"
    " OR LOWER(COALESCE(CASE WHEN json_valid(w.bib_json)"
    "      THEN json_extract(w.bib_json, '$.authors') END, '')) LIKE ? ESCAPE '\\'"
    " OR LOWER(CAST(COALESCE(CASE WHEN json_valid(w.bib_json)"
    "      THEN json_extract(w.bib_json, '$.year') END, '') AS TEXT)) LIKE ? ESCAPE '\\'"
    " OR LOWER(COALESCE(w.abstract, '')) LIKE ? ESCAPE '\\'"
    " OR LOWER(COALESCE(w.external_ids_json, '')) LIKE ? ESCAPE '\\'"
    " OR EXISTS (SELECT 1 FROM work_files wfx JOIN files fx ON fx.id = wfx.file_id"
    "            WHERE wfx.work_id = w.id AND wfx.library_id = ?"
    "            AND LOWER(fx.rel_path) LIKE ? ESCAPE '\\'))")

_WORK_SELECT = (
    "SELECT w.id AS work_id, w.id AS id, w.doi, w.title, w.first_author_family, w.kind,"
    " w.bib_json, w.abstract, w.language, w.fingerprint, w.external_ids_json,"
    " f.id AS file_id, f.rel_path, f.size_bytes, f.sha256, f.tech_state,"
    " f.validator_version, wf.is_primary, wf.status"
    " FROM work_files wf JOIN works w ON w.id = wf.work_id"
    " JOIN files f ON f.id = wf.file_id")


def _library_id_from(name: str) -> str:
    slug = "".join(ch if ch.isalnum() else "-" for ch in name.strip().casefold())
    slug = re.sub(r"-+", "-", slug).strip("-")
    if slug and slug[0].isdigit():
        slug = "lib-" + slug
    if not slug or not LIBRARY_ID_RE.match(slug):
        return "lib-" + uuid.uuid4().hex[:8]
    return slug


def _bib(work_row: dict) -> dict:
    raw = work_row.get("bib_json")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _cell(row, key, default=None):
    """``row[key]`` for a ``sqlite3.Row`` or a plain dict — never raises on a miss.

    The two row shapes reach these helpers (``sqlite3.Row`` from the paged read,
    ``dict`` from ``_work_rows``); ``sqlite3.Row`` has no ``.get``.
    """
    try:
        return row[key] if row[key] is not None else default
    except (IndexError, KeyError):
        return default


def _external_ids(work_row) -> dict:
    """Parsed ``external_ids_json``; a corrupt value reads as "no ids"."""
    raw = _cell(work_row, "external_ids_json")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(key): str(value) for key, value in parsed.items()
            if str(value or "").strip()}


def _work_rows(database, library_id: str, root: Path) -> list:
    """One grouped read: works + their files, ``exists`` computed from the disk.

    Still the reference implementation for the explicit ``state=present`` /
    ``state=missing`` filters, where the whole library genuinely has to be
    checked against the disk. The default ``state=all`` path never calls this.
    """
    rows = database._conn.execute(
        _WORK_SELECT + " WHERE wf.library_id = ?"
        " ORDER BY wf.work_id, wf.is_primary DESC, wf.id",
        (library_id,)).fetchall()
    entries = _rows_to_entries(rows, root)
    # Stable, human order: author → year → title, all case-insensitive. The
    # frontend never re-sorts, so paging and the on-screen order always agree.
    return sorted(
        entries,
        key=lambda item: (
            str(item.get("first_author_family") or "").casefold(),
            _year_key(item.get("year")),
            str(item.get("title") or "").casefold(),
        ))


def _rows_to_entries(rows, root: Path) -> list:
    """Group ``work_files ⋈ works ⋈ files`` rows, preserving their row order.

    V3.6 Wave 25 adds ``abs_path`` to every file and ``primary_abs_path`` to the
    work itself. The reason is a plain one: the batch actions on the library page
    (copy paths, send to discovery, Zotero scope) need the *absolute* PDF path of
    works that may be on other pages, and the alternative was an N+1 loop of
    ``/open-file``-style lookups for every selection change. The server already
    has ``root`` in hand while it stats each file, so composing the path here
    costs nothing and removes a whole class of "selected but path unknown" bugs.
    """
    grouped: dict = {}
    order: list = []
    for row in rows:
        entry = grouped.get(row["work_id"])
        if entry is None:
            bib = _bib(dict(row))
            entry = {
                "work_id": row["work_id"],
                "doi": row["doi"],
                "title": row["title"],
                "first_author_family": row["first_author_family"],
                "year": bib.get("year"),
                "journal": bib.get("journal"),
                "authors": list(bib.get("authors") or []),
                "kind": row["kind"],
                # Wave 15: the identity/metadata a Chinese work carries, so the
                # detail panel can show CSTR/CNKI ids and an abstract without a
                # second request.
                "external_ids": _external_ids(row),
                "abstract": _cell(row, "abstract", "") or "",
                "language": _cell(row, "language", "") or "",
                "fingerprint": _cell(row, "fingerprint", "") or "",
                "primary_abs_path": None,
                "files": [],
            }
            grouped[row["work_id"]] = entry
            order.append(row["work_id"])
        target = root / str(row["rel_path"] or "")
        try:
            size = target.stat().st_size
            present = target.is_file()
        except OSError:
            size = row["size_bytes"]
            present = False
        entry["files"].append({
            "file_id": row["file_id"],
            "rel_path": row["rel_path"],
            "abs_path": str(target),
            "exists": present,
            "size_bytes": size,
            "sha256": row["sha256"],
            "is_primary": bool(row["is_primary"]),
            "validation_status": row["tech_state"],
        })
    for entry in grouped.values():
        entry["primary_abs_path"] = _primary_abs_path(entry["files"])
    return [grouped[work_id] for work_id in order]


def _primary_abs_path(files: list) -> str | None:
    """The PDF a batch action should copy/open: primary, present, then anything.

    Order matters. A work can legitimately have a primary file that was deleted
    from disk plus a present duplicate; sending the *missing* path to Stage-0
    would fail for a reason the user cannot see. So "exists" outranks "primary",
    and "primary" only breaks ties among files that are equally usable.
    """
    if not files:
        return None
    candidates = [item for item in files if str(item.get("abs_path") or "").strip()]
    if not candidates:
        return None
    present = [item for item in candidates if item.get("exists")]
    pool = present or candidates
    primary = next((item for item in pool if item.get("is_primary")), pool[0])
    return str(primary["abs_path"])


def _like_pattern(needle: str) -> str:
    """Substring match with LIKE metacharacters escaped (ESCAPE '\\')."""
    escaped = (needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
    return "%" + escaped + "%"


def _search_clause(query: str, library_id: str) -> tuple:
    if not query:
        return "", []
    pattern = _like_pattern(query)
    # Six bibliographic columns + abstract + external ids, then the library scope
    # and the rel_path subquery.
    return _WORK_SEARCH, [pattern] * 8 + [library_id, pattern]


#: FTS5 clause for one prepared MATCH expression. ``rowid`` is the work id, so
#: the subquery is index-only; the outer join keeps the per-library scoping.
_FTS_CLAUSE = "w.id IN (SELECT rowid FROM works_fts WHERE works_fts MATCH ?)"


def _fts_query(query: str) -> str | None:
    """Turn a user query into a safe FTS5 expression, or ``None`` to skip FTS.

    Each whitespace-separated term becomes a quoted phrase with a prefix ``*``
    (implicit AND). Quoting is what makes ``OR`` / ``NEAR`` / ``-`` / ``:``
    literal instead of syntax; a term with no alphanumeric character at all
    (``-``, ``***``) cannot be a token, so the caller keeps the LIKE clause.
    """
    terms = []
    for raw in str(query or "").split():
        cleaned = raw.replace('"', "").replace("\x00", "")
        if not cleaned:
            continue
        if not any(character.isalnum() for character in cleaned):
            return None
        terms.append('"%s"*' % cleaned)
    return " ".join(terms) or None


def _fts_ready(database) -> bool:
    conn = getattr(database, "_conn", None)
    if conn is None:
        return False
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'works_fts'"
        ).fetchone() is not None
    except sqlite3.Error:
        return False


#: Trigram index clause. Same shape as ``_FTS_CLAUSE``: rowid is the work id.
_CJK_FTS_CLAUSE = "w.id IN (SELECT rowid FROM works_fts_cjk WHERE works_fts_cjk MATCH ?)"

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(str(text or "")))


def _cjk_fts_ready(database) -> bool:
    conn = getattr(database, "_conn", None)
    if conn is None:
        return False
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'works_fts_cjk'"
        ).fetchone() is not None
    except sqlite3.Error:
        return False


def _trigram_eligible(query: str) -> bool:
    """Every whitespace-separated term is long enough for a trigram index.

    A trigram index stores 3-character windows, so a 1–2 character Chinese query
    (``基因``, ``张``) can never match: asking anyway costs a query and returns
    nothing, and the LIKE path is both correct and fast at this size.
    """
    terms = [term for term in str(query or "").split() if term]
    if not terms:
        return False
    return all(len(term) >= 3 for term in terms)


def _cjk_fts_query(query: str) -> str | None:
    """Quoted phrases (implicit AND) for the trigram index, or ``None``."""
    terms = []
    for raw in str(query or "").split():
        cleaned = raw.replace('"', "").replace("\x00", "").strip()
        if len(cleaned) < 3:
            return None
        terms.append('"%s"' % cleaned)
    return " ".join(terms) or None


def _count_with(database, library_id: str, clause: str, params: list) -> int:
    sql = ("SELECT COUNT(DISTINCT wf.work_id) AS n FROM work_files wf"
           " JOIN works w ON w.id = wf.work_id WHERE wf.library_id = ?")
    if clause:
        sql += " AND " + clause
    row = database._conn.execute(sql, [library_id] + params).fetchone()
    return int(row["n"] or 0) if row is not None else 0


def _choose_search(database, library_id: str, query: str) -> tuple:
    """``(clause, params, total)`` — FTS when it can answer, LIKE when it cannot.

    The index is a *prefix* index: ``"alpha"*`` finds ``alphabet`` but nothing
    finds ``lpha``. So an FTS hit is used only when it actually returns rows;
    zero hits fall through to the original LIKE clause, which is what keeps
    every pre-Wave-11 search (``10.1000``-style DOI prefixes, mid-word
    fragments, punctuation) behaving exactly as before.

    Chinese takes a third path (Wave 15). ``works_fts`` (``unicode61``) cannot
    match inside a Chinese phrase — the whole sentence is one token — so a
    CJK query of >= 3 characters per term is offered to ``works_fts_cjk``
    (``trigram``). Anything shorter (``基因``, ``张``) cannot be answered by a
    trigram index at all and falls straight to LIKE, which now also covers
    ``abstract`` and ``external_ids_json`` so a CSTR number is searchable.
    """
    if not query:
        return "", [], None
    if _has_cjk(query):
        if _trigram_eligible(query) and _cjk_fts_ready(database):
            expression = _cjk_fts_query(query)
            if expression:
                total = _count_with(database, library_id, _CJK_FTS_CLAUSE, [expression])
                if total:
                    return _CJK_FTS_CLAUSE, [expression], total
        clause, params = _search_clause(query, library_id)
        return clause, params, _count_with(database, library_id, clause, params)
    expression = _fts_query(query)
    if expression and _fts_ready(database):
        total = _count_with(database, library_id, _FTS_CLAUSE, [expression])
        if total:
            return _FTS_CLAUSE, [expression], total
    clause, params = _search_clause(query, library_id)
    return clause, params, _count_with(database, library_id, clause, params)


def _count_works(database, library_id: str, query: str) -> int:
    clause, params = _search_clause(query, library_id)
    sql = ("SELECT COUNT(DISTINCT wf.work_id) AS n FROM work_files wf"
           " JOIN works w ON w.id = wf.work_id WHERE wf.library_id = ?")
    if clause:
        sql += " AND " + clause
    row = database._conn.execute(sql, [library_id] + params).fetchone()
    return int(row["n"] or 0) if row is not None else 0


def _count_links(database, library_id: str) -> int:
    row = database._conn.execute(
        "SELECT COUNT(*) AS n FROM work_files WHERE library_id = ?",
        (library_id,)).fetchone()
    return int(row["n"] or 0) if row is not None else 0


def _missing_works(database, library_id: str, root: Path):
    """Exact "works with no file on disk", or ``None`` when too costly to know.

    Only the *page* is allowed to touch the disk on a big library: 6,316 works
    meant 12,632 ``stat`` calls on a removable exFAT drive before the first row
    was even rendered. Below the budget the exact number is still cheap, and the
    GUI keeps showing its "缺文件" badge with no behavioural change.
    """
    total = _count_links(database, library_id)
    if total > MISSING_STAT_BUDGET_FILES:
        return None
    rows = database._conn.execute(
        "SELECT wf.work_id, f.rel_path FROM work_files wf JOIN files f ON f.id = wf.file_id"
        " WHERE wf.library_id = ?", (library_id,)).fetchall()
    present: dict = {}
    for row in rows:
        exists = present.get(row["work_id"], False)
        if exists:
            continue
        try:
            present[row["work_id"]] = (root / str(row["rel_path"] or "")).is_file()
        except OSError:
            present[row["work_id"]] = False
    return sum(1 for exists in present.values() if not exists)


def _page_of(database, library_id: str, root: Path, clause: str, params: list,
             limit: int, offset: int) -> list:
    """``LIMIT/OFFSET`` in SQL, then ``stat`` only the files on this page."""
    sql = ("SELECT w.id AS id, LOWER(COALESCE(w.first_author_family, '')) AS k_author,"
           " %s AS k_year, LOWER(COALESCE(w.title, '')) AS k_title"
           " FROM work_files wf JOIN works w ON w.id = wf.work_id"
           " WHERE wf.library_id = ?" % _YEAR_EXPR)
    if clause:
        sql += " AND " + clause
    sql += (" GROUP BY w.id ORDER BY k_author ASC, k_year ASC, k_title ASC, w.id ASC"
            " LIMIT ? OFFSET ?")
    picked = [int(row["id"]) for row in database._conn.execute(
        sql, [library_id] + params + [limit, offset]).fetchall()]
    if not picked:
        return []
    rows = database._conn.execute(
        _WORK_SELECT + " WHERE wf.library_id = ? AND wf.work_id IN (%s)"
        " ORDER BY wf.is_primary DESC, wf.id" % ",".join("?" * len(picked)),
        [library_id] + picked).fetchall()
    by_id = {entry["work_id"]: entry for entry in _rows_to_entries(rows, root)}
    return [by_id[work_id] for work_id in picked if work_id in by_id]


def _year_key(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _matches(entry: dict, needle: str) -> bool:
    if not needle:
        return True
    haystack = [
        entry.get("doi") or "", entry.get("title") or "",
        entry.get("first_author_family") or "", entry.get("journal") or "",
        str(entry.get("year") or ""), " ".join(entry.get("authors") or []),
        entry.get("abstract") or "",
        " ".join(str(value) for value in (entry.get("external_ids") or {}).values()),
    ]
    haystack.extend(name.get("rel_path") or "" for name in entry["files"])
    return any(needle in str(value).casefold() for value in haystack)


def _entry_present(entry: dict) -> bool:
    return any(item["exists"] for item in entry["files"])


def _create_library_payload(root_key: Path, name: str, raw_path: str,
                            requested_id: str) -> tuple:
    """Sync body of :func:`_create_library` — runs on a worker thread."""
    if not name or not raw_path:
        return 400, {"ok": False, "error": "E_LIBRARY_ARG",
                     "detail": "name and path are required"}
    try:
        root = Path(raw_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return 400, {"ok": False, "error": "E_LIBRARY_PATH",
                     "detail": "path does not exist"}
    if not root.is_dir():
        return 400, {"ok": False, "error": "E_LIBRARY_PATH",
                     "detail": "path is not a directory"}
    library_id = requested_id.strip().casefold() or _library_id_from(name)
    if not LIBRARY_ID_RE.match(library_id):
        return 400, {"ok": False, "error": "E_LIBRARY_ID", "detail": library_id}
    try:
        with db_access.short_db(root_key) as database:
            library = database.register_library(library_id, name, str(root))
    except DatabaseError as exc:
        if exc.code == "E_LIBRARY_DUPLICATE":
            return 409, {"ok": False, "error": exc.code, "detail": exc.detail}
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}
    return 201, {"ok": True, "library": library}


async def _create_library(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    status, body = await asyncio.to_thread(
        _create_library_payload, request.app[ROOT],
        str(payload.get("name") or "").strip(), str(payload.get("path") or "").strip(),
        str(payload.get("id") or ""))
    return _json(body, status)


def _works_payload(root_key: Path, library_id: str, query: str, state: str,
                   limit: int, offset: int):
    """Sync body of :func:`_library_works` — runs on a worker thread.

    ``state == "all"`` (the GUI default) pages in SQL and only stats the page.
    ``present``/``missing`` keep the exact full-library check, because those two
    filters exist precisely to answer "which rows lost their file".
    """
    with db_access.short_readonly_db(root_key) as database:
        library = database.get_library(library_id)
        if library is None:
            return None
        root = Path(library["root_path"])
        if state != "all":
            entries = _work_rows(database, library_id, root)
            counts = {
                "works": len(entries),
                "files": sum(len(entry["files"]) for entry in entries),
                "missing": sum(1 for entry in entries if not _entry_present(entry)),
            }
            filtered = [entry for entry in entries if _matches(entry, query)]
            if state == "present":
                filtered = [entry for entry in filtered if _entry_present(entry)]
            else:
                filtered = [entry for entry in filtered if not _entry_present(entry)]
            return {"ok": True, "library": library, "total": len(filtered),
                    "counts": counts, "missing_checked": True,
                    "limit": limit, "offset": offset,
                    "items": filtered[offset:offset + limit]}

        file_total = _count_links(database, library_id)
        works_total = _count_works(database, library_id, "")
        clause, params, matched = _choose_search(database, library_id, query)
        total = works_total if not query else int(matched or 0)
        items = _page_of(database, library_id, root, clause, params, limit, offset)
        missing = _missing_works(database, library_id, root)
        return {"ok": True, "library": library, "total": total,
                "counts": {"works": works_total, "files": file_total, "missing": missing},
                "missing_checked": missing is not None,
                "limit": limit, "offset": offset, "items": items}


async def _library_works(request: web.Request) -> web.Response:
    library_id = request.match_info["lib_id"]
    query = (request.query.get("q") or "").strip().casefold()
    state = (request.query.get("state") or "all").strip().casefold()
    if state not in WORK_STATES:
        return _json({"ok": False, "error": "E_WORK_STATE", "detail": state}, 400)
    limit = max(1, min(MAX_LIMIT, _int_or(request.query.get("limit"), DEFAULT_LIMIT)))
    offset = max(0, _int_or(request.query.get("offset"), 0))

    try:
        payload = await asyncio.to_thread(
            _works_payload, request.app[ROOT], library_id, query, state, limit, offset)
    except DatabaseError as exc:
        return _db_failure(exc)
    if payload is None:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING",
                      "detail": library_id}, 404)
    return _json(payload)


def _open_file_payload(root_key: Path, library_id: str, rel_path: str,
                       opener: Callable[[str], None]) -> tuple:
    """Sync body of :func:`_open_file` — the opener call plus its `stat` checks."""
    try:
        with db_access.short_readonly_db(root_key) as database:
            library = database.get_library(library_id)
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}
    if library is None:
        return 404, {"ok": False, "error": "E_LIBRARY_MISSING"}

    library_root = Path(library["root_path"]).resolve()
    candidate = Path(rel_path)
    if candidate.is_absolute() or rel_path.startswith("..") or "/../" in rel_path:
        return 403, {"ok": False, "error": "E_PATH_ESCAPE", "detail": rel_path}
    try:
        target = (library_root / candidate).resolve()
    except (OSError, RuntimeError):
        return 400, {"ok": False, "error": "E_PATH_INVALID", "detail": rel_path}
    if target != library_root and library_root not in target.parents:
        return 403, {"ok": False, "error": "E_PATH_ESCAPE", "detail": rel_path}
    if target.suffix.casefold() != ".pdf":
        return 400, {"ok": False, "error": "E_NOT_PDF", "detail": target.name}
    if not target.is_file():
        return 404, {"ok": False, "error": "E_FILE_MISSING", "detail": str(target)}

    try:
        opener(str(target))
    except (OSError, RuntimeError) as exc:
        return 500, {"ok": False, "error": "E_OPEN_FILE", "detail": str(exc),
                     "path": str(target)}
    return 200, {"ok": True, "path": str(target), "rel_path": rel_path}


async def _open_file(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    rel_path = str(payload.get("rel_path") or "").strip().replace("\\", "/")
    if not rel_path:
        return _json({"ok": False, "error": "E_PATH_REQUIRED"}, 400)
    status, body = await asyncio.to_thread(
        _open_file_payload, request.app[ROOT], request.match_info["lib_id"],
        rel_path, request.app[OPENER])
    return _json(body, status)


def _resolve_relative_dir(library_root: Path, raw: str) -> tuple:
    """``(rel_path, target, error_code)`` — one layer, always inside the library.

    Both browse and open-dir take a user-supplied relative path. ``..``, absolute
    paths and symlinks that resolve outside ``root_path`` are refused with
    ``E_PATH_ESCAPE`` *before* anything touches the disk, so a crafted request
    cannot even learn whether the outside path exists.
    """
    text = str(raw or "").strip().replace("\\", "/")
    # Absolute paths are refused before normalisation, otherwise "/etc" would
    # silently become the harmless-looking relative "etc".
    if text.startswith("/") or re.match(r"^[A-Za-z]:", text):
        return None, None, "E_PATH_ESCAPE"
    text = text.strip("/")
    if text in ("", "."):
        return "", library_root, None
    parts = [part for part in text.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        return None, None, "E_PATH_ESCAPE"
    try:
        target = library_root.joinpath(*parts).resolve()
    except (OSError, RuntimeError):
        return None, None, "E_PATH_INVALID"
    if target != library_root and library_root not in target.parents:
        return None, None, "E_PATH_ESCAPE"
    return "/".join(parts), target, None


#: One SQL statement can carry at most ~999 bound values; 500 leaves headroom.
_HINT_CHUNK = 500


def _browse_hints(database, library_id: str, rel_paths: list) -> dict:
    """``rel_path`` -> bibliographic hint for **only** the paths asked about.

    The old version loaded every ``work_files`` row in the library (6,316 of
    them) to decorate a folder that usually holds fewer than 200 files. Now the
    query is scoped to the entries ``os.scandir`` just returned.
    """
    index: dict = {}
    if not rel_paths:
        return index
    forward = [rel for rel in rel_paths]
    for start in range(0, len(forward), _HINT_CHUNK):
        chunk = forward[start:start + _HINT_CHUNK]
        rows = database._conn.execute(
            "SELECT f.rel_path, wf.work_id, w.doi, w.title, w.bib_json"
            " FROM work_files wf JOIN works w ON w.id = wf.work_id"
            " JOIN files f ON f.id = wf.file_id"
            " WHERE wf.library_id = ? AND f.rel_path IN (%s)" % ",".join("?" * len(chunk)),
            [library_id] + chunk).fetchall()
        _absorb_hints(index, rows)
    # Legacy rows may still carry Windows separators; ask for those by name
    # instead of scanning the library with REPLACE(), which would defeat the index.
    legacy = [rel.replace("/", "\\") for rel in rel_paths if "/" in rel]
    for start in range(0, len(legacy), _HINT_CHUNK):
        chunk = legacy[start:start + _HINT_CHUNK]
        rows = database._conn.execute(
            "SELECT f.rel_path, wf.work_id, w.doi, w.title, w.bib_json"
            " FROM work_files wf JOIN works w ON w.id = wf.work_id"
            " JOIN files f ON f.id = wf.file_id"
            " WHERE wf.library_id = ? AND f.rel_path IN (%s)" % ",".join("?" * len(chunk)),
            [library_id] + chunk).fetchall()
        _absorb_hints(index, rows)
    return index


def _absorb_hints(index: dict, rows) -> None:
    for row in rows:
        rel = str(row["rel_path"] or "").replace("\\", "/")
        if not rel or rel in index:
            continue
        bib = _bib(dict(row))
        index[rel] = {
            "work_id": row["work_id"],
            "doi": row["doi"],
            "title": row["title"],
            "year": bib.get("year"),
        }


def _browse_payload(root_key: Path, library_id: str, raw_path,
                    hints_of: Callable[[object, str, list], dict] | None = None) -> tuple:
    """Sync body of :func:`_browse` — one ``scandir`` plus one scoped query.

    ``hints_of`` is a test seam, not a feature: the V3.0-W6 perf test asserts
    that a 1-file folder triggers exactly one hint query, and it watches that by
    patching the facade's ``_browse_hints``. Production passes nothing.
    """
    hints_of = hints_of or _browse_hints
    try:
        with db_access.short_readonly_db(root_key) as database:
            library = database.get_library(library_id)
            if library is None:
                return 404, {"ok": False, "error": "E_LIBRARY_MISSING",
                             "detail": library_id}
            library_root = Path(library["root_path"]).resolve()
            rel_path, target, error = _resolve_relative_dir(library_root, raw_path)
            if error:
                status = 403 if error == "E_PATH_ESCAPE" else 400
                return status, {"ok": False, "error": error, "detail": raw_path or ""}
            if not target.is_dir():
                return 404, {"ok": False, "error": "E_DIR_MISSING", "detail": rel_path}

            dirs, files, wanted = [], [], []
            try:
                with os.scandir(target) as entries:
                    for entry in entries:
                        if entry.name.startswith("."):
                            continue  # .staging and friends are internal, never browsable
                        child_rel = "%s/%s" % (rel_path, entry.name) if rel_path else entry.name
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                dirs.append({"name": entry.name, "rel_path": child_rel})
                                continue
                            # A symlink could point anywhere; its target is not this
                            # library's business, so it is simply not listed.
                            if entry.is_symlink():
                                continue
                            if not entry.name.casefold().endswith(".pdf") or not entry.is_file():
                                continue
                            size = entry.stat().st_size
                        except OSError:
                            continue
                        wanted.append(child_rel)
                        files.append({
                            "name": entry.name,
                            "rel_path": child_rel,
                            # V3.6 Wave 25: the batch bar in 「目录浏览」 copies and
                            # hands off absolute paths; the client already gets
                            # ``root_path``, but composing the join in two places is
                            # how separator bugs get born. One authority: here.
                            "abs_path": os.path.join(str(library_root), *child_rel.split("/")),
                            "size_bytes": size,
                            "indexed": False,
                            "work_id": None,
                            "doi": None,
                            "title": None,
                            "year": None,
                        })
            except OSError as exc:
                return 404, {"ok": False, "error": "E_DIR_MISSING", "detail": str(exc)}

            hints = hints_of(database, library_id, wanted)
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}

    for item in files:
        hint = hints.get(item["rel_path"])
        if hint:
            item.update({"indexed": True, "work_id": hint["work_id"], "doi": hint["doi"],
                         "title": hint["title"], "year": hint["year"]})

    dirs.sort(key=lambda item: item["name"].casefold())
    files.sort(key=lambda item: item["name"].casefold())

    breadcrumbs = [{"name": "库根", "rel_path": ""}]
    walked = []
    for part in [part for part in rel_path.split("/") if part]:
        walked.append(part)
        breadcrumbs.append({"name": part, "rel_path": "/".join(walked)})

    return 200, {
        "ok": True,
        "library_id": library_id,
        "root_path": str(library_root),
        "rel_path": rel_path,
        "breadcrumbs": breadcrumbs,
        "dirs": dirs,
        "files": files,
    }


async def _browse(request: web.Request) -> web.Response:
    """Single-level listing. Never recursive: one ``os.scandir`` per request."""
    status, body = await asyncio.to_thread(
        _browse_payload, request.app[ROOT], request.match_info["lib_id"],
        request.query.get("path"))
    return _json(body, status)


def _open_dir_payload(root_key: Path, library_id: str, raw_path,
                      opener: Callable[[str], None]) -> tuple:
    """Sync body of :func:`_open_dir`."""
    try:
        with db_access.short_readonly_db(root_key) as database:
            library = database.get_library(library_id)
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}
    if library is None:
        return 404, {"ok": False, "error": "E_LIBRARY_MISSING"}

    library_root = Path(library["root_path"]).resolve()
    rel_path, target, error = _resolve_relative_dir(library_root, raw_path)
    if error:
        return (403 if error == "E_PATH_ESCAPE" else 400), {
            "ok": False, "error": error, "detail": str(raw_path or "")}
    if not target.is_dir():
        return 404, {"ok": False, "error": "E_DIR_MISSING", "detail": rel_path}

    try:
        opener(str(target))
    except (OSError, RuntimeError) as exc:
        return 500, {"ok": False, "error": "E_OPEN_DIR", "detail": str(exc),
                     "path": str(target)}
    return 200, {"ok": True, "path": str(target), "rel_path": rel_path}


async def _open_dir(request: web.Request) -> web.Response:
    """Open the library root (or a subdirectory) in the OS file manager."""
    payload = await _read_json(request)
    status, body = await asyncio.to_thread(
        _open_dir_payload, request.app[ROOT], request.match_info["lib_id"],
        payload.get("rel_path"), request.app[OPENER])
    return _json(body, status)


def _probe_payload(root_key: Path, library_id: str) -> tuple:
    """Sync body of :func:`_unindexed_probe` — a bounded walk, on a worker thread."""
    try:
        with db_access.short_readonly_db(root_key) as database:
            library = database.get_library(library_id)
            if library is None:
                return 404, {"ok": False, "error": "E_LIBRARY_MISSING",
                             "detail": library_id}
            rows = database._conn.execute(
                "SELECT rel_path FROM files WHERE library_id = ?", (library_id,)
            ).fetchall()
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}

    indexed = {str(row["rel_path"]).replace("\\", "/") for row in rows}
    library_root = Path(library["root_path"])
    started = time.monotonic()
    sampled = 0
    pdfs_seen = 0
    truncated = False
    has_unindexed = False
    stack: list = [("", library_root)]
    while stack:
        rel_dir, current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                entries = list(iterator)
        except OSError:
            continue
        for entry in entries:
            sampled += 1
            if sampled > PROBE_MAX_PATHS or (time.monotonic() - started) > PROBE_BUDGET_SECONDS:
                truncated = True
                break
            try:
                if entry.is_dir(follow_symlinks=False):
                    if (entry.name.startswith(".")
                            or entry.name.casefold() in PROBE_SKIP_DIRS):
                        continue
                    stack.append((("%s/%s" % (rel_dir, entry.name)).lstrip("/"),
                                  Path(entry.path)))
                    continue
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                if not entry.name.casefold().endswith(".pdf"):
                    continue
                pdfs_seen += 1
                rel = ("%s/%s" % (rel_dir, entry.name)).lstrip("/")
                if rel not in indexed:
                    has_unindexed = True
            except OSError:
                continue
        if truncated or has_unindexed:
            break

    return 200, {"ok": True, "library_id": library_id, "indexed_files": len(indexed),
                 "disk_pdfs_sampled": pdfs_seen, "truncated": truncated,
                 "has_unindexed": has_unindexed}


async def _unindexed_probe(request: web.Request) -> web.Response:
    """Cheap "are there PDFs on disk that the DB has never seen?" check."""
    status, body = await asyncio.to_thread(
        _probe_payload, request.app[ROOT], request.match_info["lib_id"])
    return _json(body, status)


def _library_counts(database, library_id: str) -> dict:
    """What the confirmation dialog needs: files, distinct works, queued jobs."""
    row = database._conn.execute(
        "SELECT COUNT(*) AS n FROM files WHERE library_id = ?", (library_id,)).fetchone()
    file_count = int(row["n"] or 0) if row is not None else 0
    row = database._conn.execute(
        "SELECT COUNT(DISTINCT work_id) AS n FROM work_files WHERE library_id = ?",
        (library_id,)).fetchone()
    work_count = int(row["n"] or 0) if row is not None else 0
    row = database._conn.execute(
        "SELECT COUNT(*) AS n FROM jobs WHERE library_id = ?", (library_id,)).fetchone()
    job_count = int(row["n"] or 0) if row is not None else 0
    return {"file_count": file_count, "work_count": work_count, "job_count": job_count}


def _delete_library_payload(root_key: Path, library_id: str, *, force: bool,
                            reassign_children: bool) -> tuple:
    """Sync body of :func:`_delete_library` — runs on a worker thread.

    **Deregistration, never deletion.** The only thing this can destroy is the
    library's *registration* plus the index rows that pointed into it; every PDF,
    every folder and every mtime on disk stays exactly where it is. A non-empty
    library is refused until the caller confirms, because "remove this library"
    and "throw away 6,000 index rows" must never be the same click.
    """
    from ..adoption.adopt import remove_library

    if db_access.maintenance_busy() or db_access.adopt_busy() or db_access.stage2_busy():
        return 409, {"ok": False, "error": "E_DB_BUSY",
                     "detail": "a scan or plan is running; retry when it finishes",
                     "busy": True}
    confirmed = bool(force or reassign_children)
    try:
        with db_access.short_db(root_key) as database:
            library = database.get_library(library_id)
            if library is None:
                return 404, {"ok": False, "error": "E_LIBRARY_MISSING",
                             "detail": library_id}
            counts = _library_counts(database, library_id)
            if (counts["file_count"] or counts["job_count"]) and not confirmed:
                return 409, {
                    "ok": False,
                    "error": "E_LIBRARY_NON_EMPTY",
                    "detail": "library %s still owns %d files and %d works; pass "
                              "force=true (or reassign_children=true) to deregister it"
                              % (library_id, counts["file_count"], counts["work_count"]),
                    "library": library,
                    **counts,
                }
            # ``reassign_children=True`` is what makes this safe *and* lossless:
            # it takes the online backup first, hands every file that lives under
            # a still-registered child library to that child, and only then drops
            # the rows nobody else claims.
            result = remove_library(database, library_id, reassign_children=True,
                                    backup=True)
    except DatabaseError as exc:
        if exc.code == "E_LIBRARY_MISSING":
            return 404, {"ok": False, "error": exc.code, "detail": exc.detail}
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}

    backup = result.get("backup") or {}
    return 200, {
        "ok": True,
        "library_id": library_id,
        "library": {"id": library["id"], "name": library["name"],
                    "root_path": library["root_path"]},
        "removed_files": int(result.get("files_removed") or 0),
        "reassigned_files": int(result.get("files_reassigned") or 0),
        "merged_files": int(result.get("files_merged") or 0),
        "removed_works": int(result.get("works_removed") or 0),
        "backup_path": str(backup.get("path") or ""),
        # The contract, spelled out in the payload so the UI can print it without
        # trusting its own copy of the sentence.
        "disk_touched": False,
    }


async def _delete_library(request: web.Request) -> web.Response:
    """``DELETE /api/libraries/{lib_id}`` — unregister, never unlink.

    Flags arrive either as query parameters or in a JSON body (``force`` /
    ``reassign_children``), because a fetch with a body on DELETE is legal but
    some clients still refuse to send one.
    """
    payload = await _read_json(request)
    try:
        status, body = await asyncio.to_thread(
            _delete_library_payload, request.app[ROOT], request.match_info["lib_id"],
            force=_truthy(payload.get("force", request.query.get("force"))),
            reassign_children=_truthy(payload.get(
                "reassign_children", request.query.get("reassign_children"))))
    except DatabaseError as exc:
        return _db_failure(exc)
    return _json(body, status)


#: Wave 47A: hard cap on one ``/works/remove`` request. The removal itself is a
#: handful of SQL statements, but a single selection is a human gesture and the
#: UI never offers more rows than this at once.
REMOVE_WORKS_LIMIT = 2000


def _remove_library_works_payload(root_key: Path, library_id: str,
                                  raw_work_ids) -> tuple:
    """Sync body of :func:`_remove_library_works` — runs on a worker thread.

    **Index-only removal.** The library's ``work_files`` links for the selected
    works go first, then any ``files`` / ``works`` rows left without a single
    link (``identity_evidence`` is cleared explicitly). Not one PDF, folder or
    mtime on disk is read for writing: ``disk_touched`` is always ``False``.
    Nothing in here calls into the filesystem at all.
    """
    if not isinstance(raw_work_ids, list) or not raw_work_ids:
        return 400, {"ok": False, "error": "E_BAD_INPUT",
                     "detail": "work_ids 必须是非空整数列表"}
    if len(raw_work_ids) > REMOVE_WORKS_LIMIT:
        return 400, {"ok": False, "error": "E_BAD_INPUT",
                     "detail": "一次最多移除 %d 条记录" % REMOVE_WORKS_LIMIT}
    work_ids: list = []
    seen: set = set()
    for value in raw_work_ids:
        if isinstance(value, (bool, float)):
            return 400, {"ok": False, "error": "E_BAD_INPUT",
                         "detail": "work_ids 里的 %r 不是正整数" % (value,)}
        try:
            number = int(value)
        except (TypeError, ValueError):
            return 400, {"ok": False, "error": "E_BAD_INPUT",
                         "detail": "work_ids 里的 %r 不是正整数" % (value,)}
        if number <= 0:
            return 400, {"ok": False, "error": "E_BAD_INPUT",
                         "detail": "work_ids 里的 %r 不是正整数" % (value,)}
        if number not in seen:
            seen.add(number)
            work_ids.append(number)

    if db_access.maintenance_busy() or db_access.adopt_busy() or db_access.stage2_busy():
        return 409, {"ok": False, "error": "E_DB_BUSY",
                     "detail": "a scan or plan is running; retry when it finishes",
                     "busy": True}
    try:
        with db_access.short_db(root_key) as database:
            result = database.remove_library_works(library_id, work_ids)
    except DatabaseError as exc:
        if exc.code == "E_LIBRARY_MISSING":
            return 404, {"ok": False, "error": exc.code, "detail": exc.detail}
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}
    return 200, {"ok": True, **result}


async def _remove_library_works(request: web.Request) -> web.Response:
    """``POST /api/libraries/{lib_id}/works/remove`` — drop index rows only.

    Body: ``{"work_ids": [1, 2, ...]}``. Every PDF stays exactly where it is.
    """
    payload = await _read_json(request)
    status, body = await asyncio.to_thread(
        _remove_library_works_payload, request.app[ROOT],
        request.match_info["lib_id"], payload.get("work_ids"))
    return _json(body, status)


def add_routes(app: web.Application) -> None:
    """Mount the read side; called once by :func:`library_api.add_routes`.

    Literal ``/api/libraries/<word>`` paths are declared by the plan and adopt
    slices *after* the ``{lib_id}`` routes below. That reordering is safe by
    inspection: the second segment of every literal path (``adopt``, ``plans``)
    is never a suffix this slice declares, so no wildcard pattern can match it.
    """
    router = app.router
    router.add_post("/api/libraries", _create_library)
    router.add_get("/api/libraries/{lib_id}/unindexed-probe", _unindexed_probe)
    router.add_get("/api/libraries/{lib_id}/works", _library_works)
    router.add_get("/api/libraries/{lib_id}/browse", _browse)
    router.add_post("/api/libraries/{lib_id}/open-file", _open_file)
    router.add_post("/api/libraries/{lib_id}/open-dir", _open_dir)
    # V4.3.1 Wave 47A: drop selected works from one library's index. Only DB rows
    # move; disk PDFs are never unlinked, so ``disk_touched`` is always False.
    router.add_post("/api/libraries/{lib_id}/works/remove", _remove_library_works)
    # V3.4 Wave 20: deregistration. Declared last, and it can never swallow the
    # literal three-segment paths above — ``DELETE /api/libraries/adopt/status``
    # has one more segment than this pattern.
    router.add_delete("/api/libraries/{lib_id}", _delete_library)
