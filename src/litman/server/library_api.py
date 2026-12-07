"""Library management, read-only browsing, PDF opening and two-phase plans.

V3.0-M3. Four rules, in the order they matter:

* **Every handler goes through :func:`db_access.short_db`; pure reads go through :func:`db_access.short_readonly_db`.**
  taken for one request and released before the response leaves — the embedded
  terminal may call ``export`` at any moment and must never see ``E_DB_LOCKED``
  because a browser tab is idle.
* **Browsing is read-only.** ``/works`` never hashes, validates or touches a
  file: it stats ``rel_path`` to answer "does this row still exist on disk",
  because the DB is not allowed to claim what it cannot see.
* **Destructive work is two-phase (ADR-0003).** ``/plan`` produces a read-only
  plan file and nothing else; ``/apply`` refuses to run without a non-empty
  human summary, records a one-shot approval and only then calls the existing
  :func:`litman.archive.apply_plan`. There is no ``--yes`` path anywhere.
* **Opening a PDF is an authorisation check, not a convenience.** The requested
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
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from aiohttp import web

from ..archive import PlanError, apply_plan, plan_dedup, plan_organize
from ..archive import planner as planner_mod
from ..db import DatabaseError
from ..portable import init_portable_root
from . import db_access
from .task_runner import TASKS, TaskCancelled

LIBRARY_ID_RE = re.compile(r"^[a-z][a-z0-9._-]{0,39}$")
PLAN_KINDS = ("dedup", "organize")
#: A plan file is named by the first 16 hex chars of its own digest. The client
#: may send the stem or the full 64-char sha; both are accepted, nothing else is.
PLAN_FILE_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")
WORK_STATES = ("all", "present", "missing")
DEFAULT_LIMIT = 100
MAX_LIMIT = 500

#: Injected by :func:`add_routes`; tests swap the opener so no reader is spawned.
OPENER = web.AppKey("library_opener", object)
ROOT = web.AppKey("library_root", Path)
ADOPT = web.AppKey("library_adopt", object)

#: The probe is a courtesy check, not a scan: 0.35 s / 400 paths, whichever
#: comes first, and it runs on a worker thread so the event loop keeps serving.
PROBE_BUDGET_SECONDS = 0.35
PROBE_MAX_PATHS = 400
PROBE_SKIP_DIRS = frozenset({"_imported", "__pycache__", ".git", ".staging", "node_modules"})

#: Below this many links the exact "how many works have no file on disk" is
#: cheap enough to answer on every request; above it the answer would require
#: one ``stat`` per file (15k syscalls on a removable drive), so the page
#: reports ``missing: null`` instead of freezing the UI to count it.
MISSING_STAT_BUDGET_FILES = 500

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
    " OR EXISTS (SELECT 1 FROM work_files wfx JOIN files fx ON fx.id = wfx.file_id"
    "            WHERE wfx.work_id = w.id AND wfx.library_id = ?"
    "            AND LOWER(fx.rel_path) LIKE ? ESCAPE '\\'))")

_WORK_SELECT = (
    "SELECT w.id AS work_id, w.id AS id, w.doi, w.title, w.first_author_family, w.kind,"
    " w.bib_json, f.id AS file_id, f.rel_path, f.size_bytes, f.sha256, f.tech_state,"
    " f.validator_version, wf.is_primary, wf.status"
    " FROM work_files wf JOIN works w ON w.id = wf.work_id"
    " JOIN files f ON f.id = wf.file_id")


def _json(payload: dict, status: int = 200) -> web.Response:
    return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})


async def _read_json(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise web.HTTPBadRequest(text=json.dumps(
            {"ok": False, "error": "E_BAD_JSON"}, ensure_ascii=False),
            content_type="application/json") from None
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text=json.dumps(
            {"ok": False, "error": "E_BAD_JSON"}, ensure_ascii=False),
            content_type="application/json")
    return payload


def _db_status(error: DatabaseError) -> int:
    return 409 if error.code == "E_DB_LOCKED" else 503


def _db_failure(error: DatabaseError) -> web.Response:
    return _json({"ok": False, "error": error.code, "detail": error.detail,
                  "busy": error.code == "E_DB_LOCKED"}, _db_status(error))


def _plan_error_status(code: str) -> int:
    if code in ("E_APPROVAL_REQUIRED", "E_APPROVAL_MISSING", "E_APPROVAL_PLAN_MISMATCH",
                "E_APPROVAL_LIBRARY_MISMATCH", "E_APPROVAL_CONSUMED", "E_APPROVAL_EXPIRED",
                "E_APPROVAL_UNKNOWN", "E_PLAN_TAMPERED", "E_PLAN_MISSING"):
        return 400
    if code in ("E_TARGET_DRIFT", "E_OP_FAILED", "E_TARGET_EXISTS"):
        return 409
    return 400


def default_opener(path: str) -> None:
    """Hand a path to the OS default application (never used in tests)."""
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606 - local file, user-initiated
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])  # noqa: S603,S607
    else:
        subprocess.Popen(["xdg-open", path])  # noqa: S603,S607


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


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


def _int_or(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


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
    """Group ``work_files ⋈ works ⋈ files`` rows, preserving their row order."""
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
            "exists": present,
            "size_bytes": size,
            "sha256": row["sha256"],
            "is_primary": bool(row["is_primary"]),
            "validation_status": row["tech_state"],
        })
    return [grouped[work_id] for work_id in order]


def _like_pattern(needle: str) -> str:
    """Substring match with LIKE metacharacters escaped (ESCAPE '\\')."""
    escaped = (needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
    return "%" + escaped + "%"


def _search_clause(query: str, library_id: str) -> tuple:
    if not query:
        return "", []
    pattern = _like_pattern(query)
    return _WORK_SEARCH, [pattern] * 6 + [library_id, pattern]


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
    """
    if not query:
        return "", [], None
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
    ]
    haystack.extend(name.get("rel_path") or "" for name in entry["files"])
    return any(needle in str(value).casefold() for value in haystack)


def _entry_present(entry: dict) -> bool:
    return any(item["exists"] for item in entry["files"])


# --------------------------------------------------------------------------- #
# handlers
# --------------------------------------------------------------------------- #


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


def _browse_payload(root_key: Path, library_id: str, raw_path) -> tuple:
    """Sync body of :func:`_browse` — one ``scandir`` plus one scoped query."""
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
                            "size_bytes": size,
                            "indexed": False,
                            "work_id": None,
                            "doi": None,
                            "title": None,
                            "year": None,
                        })
            except OSError as exc:
                return 404, {"ok": False, "error": "E_DIR_MISSING", "detail": str(exc)}

            hints = _browse_hints(database, library_id, wanted)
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


def _plan_with(database, root_key: Path, library_id: str, kind: str, recursive: bool,
               strict_rename: bool = False, on_progress=None, cancel_event=None) -> tuple:
    """Planning body shared by the sync endpoint and the background task."""
    try:
        library = database.get_library(library_id)
        if library is None:
            return 404, {"ok": False, "error": "E_LIBRARY_MISSING",
                         "detail": library_id}
        if kind == "dedup":
            plan = plan_dedup(database, library_id, on_progress=on_progress,
                              cancel_event=cancel_event)
        else:
            plan = plan_organize(database, library_id, recursive=recursive,
                                 strict_rename=strict_rename,
                                 on_progress=on_progress, cancel_event=cancel_event)
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}
    except PlanError as exc:
        return 400, {"ok": False, "error": exc.code, "detail": exc.detail}

    paths = init_portable_root(root_key)
    plan_dir = paths.temp / "ui_plans"
    plan_dir.mkdir(parents=True, exist_ok=True)
    plan_path = planner_mod.write_plan(
        plan, plan_dir / ("%s.json" % plan["plan_sha256"][:16]))

    return 200, {
        "ok": True,
        "kind": kind,
        "library_id": library_id,
        # V3.1 Wave 7: the inspector strips this prefix so a 900-action table
        # shows ``Papers/2020/x.pdf`` instead of an absolute path on every row.
        "library_root": str(Path(library["root_path"]).resolve()),
        "plan_sha256": plan["plan_sha256"],
        "plan_path": str(plan_path),
        "summary": plan.get("summary", {}),
        "review_required": plan.get("review_required", []),
        "actions": plan.get("actions", []),
        "recursive": bool(plan.get("recursive")),
        "strict_rename": bool(strict_rename),
    }


def _plan_payload(root_key: Path, library_id: str, kind: str, recursive: bool,
                  strict_rename: bool = False, on_progress=None,
                  cancel_event=None) -> tuple:
    """Sync body of :func:`_plan` — planning walks the disk, so never on the loop."""
    try:
        with db_access.short_db(root_key) as database:
            return _plan_with(database, root_key, library_id, kind, recursive,
                              strict_rename, on_progress, cancel_event)
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}


def _plan_task(root_key: Path, library_id: str, kind: str, recursive: bool,
               strict_rename: bool, emit, cancel) -> dict:
    """Worker body for ``/plan/start``: owns the database, streams, can be stopped."""
    db_access.set_maintenance_busy(True)
    try:
        with db_access.owned_db(root_key) as database:
            status, body = _plan_with(database, root_key, library_id, kind, recursive,
                                      strict_rename,
                                      on_progress=emit, cancel_event=cancel)
    finally:
        db_access.set_maintenance_busy(False)
    if status == 200:
        return body
    if body.get("error") == "E_PLAN_CANCELLED":
        raise TaskCancelled(body.get("detail") or "cancelled")
    raise PlanError(body.get("error") or "E_PLAN_FAILED", body.get("detail") or "")


def _apply_with(database, root_key: Path, library_id: str, plan_sha: str, summary: str,
                on_progress=None, cancel_event=None) -> tuple:
    """Executing body shared by the sync endpoint and the background task."""
    paths = init_portable_root(root_key)
    plan_path = paths.temp / "ui_plans" / ("%s.json" % plan_sha[:16])
    if not plan_path.is_file():
        return 400, {"ok": False, "error": "E_PLAN_MISSING", "detail": plan_sha}
    try:
        plan = planner_mod.read_plan(plan_path)
    except (OSError, ValueError, PlanError) as exc:
        code = getattr(exc, "code", "E_PLAN_INVALID")
        return 400, {"ok": False, "error": code, "detail": str(exc)}
    if plan.get("library_id") != library_id:
        return 400, {"ok": False, "error": "E_PLAN_LIBRARY_MISMATCH",
                     "detail": library_id}
    if plan.get("plan_sha256") != plan_sha:
        return 400, {"ok": False, "error": "E_PLAN_DIGEST"}

    try:
        if database.get_library(library_id) is None:
            return 404, {"ok": False, "error": "E_LIBRARY_MISSING",
                         "detail": library_id}
        approval = database.record_plan_approval(plan_sha, library_id, summary)
        result = apply_plan(database, plan, approval["approval_id"],
                            on_progress=on_progress, cancel_event=cancel_event)
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}
    except PlanError as exc:
        return _plan_error_status(exc.code), {
            "ok": False, "error": exc.code, "detail": exc.detail, "plan_sha256": plan_sha}
    finally:
        # Single-use by construction: the approval was consumed either way.
        try:
            plan_path.unlink(missing_ok=True)
        except OSError:
            pass

    return 200, {"ok": True, "approval_id": approval["approval_id"],
                 "expires_at": approval["expires_at"],
                 "plan_sha256": plan_sha, "kind": plan.get("kind"),
                 "applied": result["executed"], "count": result["count"],
                 "total": result.get("total", len(plan.get("actions", []))),
                 "cancelled": bool(result.get("cancelled")),
                 "remaining": int(result.get("remaining", 0)),
                 "reconcile": result.get("reconcile", []),
                 "summary": plan.get("summary", {})}


def _apply_payload(root_key: Path, library_id: str, plan_sha: str, summary: str,
                   on_progress=None, cancel_event=None) -> tuple:
    """Sync body of :func:`_apply` — moves files, so it must not block the loop."""
    try:
        with db_access.short_db(root_key) as database:
            return _apply_with(database, root_key, library_id, plan_sha, summary,
                               on_progress, cancel_event)
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}


def _apply_task(root_key: Path, library_id: str, plan_sha: str, summary: str,
                emit, cancel) -> dict:
    """Worker body for ``/apply/start``; a mid-run cancel returns normally."""
    db_access.set_maintenance_busy(True)
    try:
        with db_access.owned_db(root_key) as database:
            status, body = _apply_with(database, root_key, library_id, plan_sha, summary,
                                       on_progress=emit, cancel_event=cancel)
    finally:
        db_access.set_maintenance_busy(False)
    if status == 200:
        return body
    raise PlanError(body.get("error") or "E_APPLY_FAILED", body.get("detail") or "")


def _read_plan_request(payload: dict) -> tuple:
    plan_sha = str(payload.get("plan_sha256") or "").strip().lower()
    summary = str(payload.get("confirm_summary") or "").strip()
    if len(plan_sha) != 64 or any(ch not in "0123456789abcdef" for ch in plan_sha):
        return None, None, {"ok": False, "error": "E_PLAN_DIGEST"}
    # ADR-0003: a blank summary means nobody looked at the plan.
    if not summary:
        return None, None, {"ok": False, "error": "E_APPROVAL_REQUIRED",
                            "detail": "confirm_summary must describe what the operator approved"}
    return plan_sha, summary, None


def _task_conflict(runner) -> web.Response | None:
    """One database-owning job at a time, whichever kind it is."""
    busy = (runner.busy(kind="plan") or runner.busy(kind="apply")
            or runner.busy(kind="adopt") or db_access.any_batch_busy())
    if busy:
        return _json({"ok": False, "error": "E_TASK_BUSY",
                      "detail": "another long job already owns the database",
                      "task": busy}, 409)
    return None


async def _plan(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    kind = str(payload.get("kind") or "").strip().casefold()
    if kind not in PLAN_KINDS:
        return _json({"ok": False, "error": "E_PLAN_KIND", "detail": kind}, 400)
    status, body = await asyncio.to_thread(
        _plan_payload, request.app[ROOT], request.match_info["lib_id"], kind,
        bool(payload.get("recursive", False)), bool(payload.get("strict_rename", False)))
    return _json(body, status)


async def _plan_start(request: web.Request) -> web.Response:
    """202 + a task id. Same plan, same digest, but nobody holds a request open."""
    library_id = request.match_info["lib_id"]
    payload = await _read_json(request)
    kind = str(payload.get("kind") or "").strip().casefold()
    if kind not in PLAN_KINDS:
        return _json({"ok": False, "error": "E_PLAN_KIND", "detail": kind}, 400)
    runner = request.app[TASKS]
    conflict = _task_conflict(runner)
    if conflict is not None:
        return conflict
    root_key: Path = request.app[ROOT]
    try:
        known = await asyncio.to_thread(_library_exists, root_key, library_id)
    except DatabaseError as exc:
        return _db_failure(exc)
    if not known:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING", "detail": library_id}, 404)
    recursive = bool(payload.get("recursive", False))
    strict_rename = bool(payload.get("strict_rename", False))
    snapshot = runner.start(
        "plan",
        lambda emit, cancel: _plan_task(root_key, library_id, kind, recursive,
                                        strict_rename, emit, cancel),
        library_id=library_id, message="plan:%s" % kind)
    return _json({"ok": True, "task_id": snapshot["task_id"], "task": snapshot}, 202)


async def _apply(request: web.Request) -> web.Response:
    plan_sha, summary, error = _read_plan_request(await _read_json(request))
    if error is not None:
        return _json(error, 400)
    status, body = await asyncio.to_thread(
        _apply_payload, request.app[ROOT], request.match_info["lib_id"], plan_sha, summary)
    return _json(body, status)


async def _apply_start(request: web.Request) -> web.Response:
    """202 + a task id; the approval is still consumed exactly once, inside."""
    library_id = request.match_info["lib_id"]
    plan_sha, summary, error = _read_plan_request(await _read_json(request))
    if error is not None:
        return _json(error, 400)
    runner = request.app[TASKS]
    conflict = _task_conflict(runner)
    if conflict is not None:
        return conflict
    root_key: Path = request.app[ROOT]
    snapshot = runner.start(
        "apply",
        lambda emit, cancel: _apply_task(root_key, library_id, plan_sha, summary, emit, cancel),
        library_id=library_id, message="apply")
    return _json({"ok": True, "task_id": snapshot["task_id"], "task": snapshot,
                  "plan_sha256": plan_sha}, 202)


def _plan_open_payload(root_key: Path, name: str, opener: Callable[[str], None]) -> tuple:
    """Resolve one plan file inside ``temp/ui_plans`` and hand it to the OS.

    The inspector's "打开计划 JSON" button exists for the case where the GUI's
    own rendering is not enough. It is a *read* of a file we wrote ourselves, so
    the only thing to prove is that the client cannot walk out of the directory:
    the digest is re-matched here and the resolved path is re-checked against the
    plan directory, which also defeats symlink/junction games.
    """
    raw = str(name or "").strip()
    if raw.casefold().endswith(".json"):
        raw = raw[:-5]
    if not PLAN_FILE_RE.match(raw):
        return 400, {"ok": False, "error": "E_PLAN_DIGEST", "detail": str(name or "")}
    paths = init_portable_root(root_key)
    plan_dir = (paths.temp / "ui_plans").resolve()
    target = (plan_dir / ("%s.json" % raw[:16].lower())).resolve()
    try:
        target.relative_to(plan_dir)
    except ValueError:
        return 400, {"ok": False, "error": "E_PLAN_DIGEST", "detail": str(name or "")}
    if not target.is_file():
        return 404, {"ok": False, "error": "E_PLAN_MISSING", "detail": raw[:16].lower()}
    try:
        opener(str(target))
    except OSError as exc:
        return 500, {"ok": False, "error": "E_OPEN_FAILED", "detail": str(exc)}
    return 200, {"ok": True, "path": str(target)}


async def _plan_open(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    status, body = await asyncio.to_thread(
        _plan_open_payload, request.app[ROOT], payload.get("plan_sha256"),
        request.app[OPENER])
    return _json(body, status)


def _parse_stamp(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _with_derived_progress(state: dict) -> dict:
    """Add the four fields every progress bar needs, in one place.

    The adopt panel used to receive raw counters (``processed`` / ``total``) and
    had to invent a percentage, an elapsed time and an ETA on the client — which
    is why it could show ``0/0`` while walking 15,000 files. The numbers are the
    same; they are just derived where the data is.
    """
    total = int(state.get("total") or 0)
    done = int(state.get("processed") or 0)
    state["done"] = done
    state["total"] = total
    state["percent"] = int(round(min(done, total) * 100.0 / total)) if total else None
    started = _parse_stamp(state.get("started_at"))
    finished = _parse_stamp(state.get("finished_at"))
    elapsed_ms = 0
    if started is not None:
        elapsed_ms = int(((finished or datetime.now(timezone.utc)) - started)
                         .total_seconds() * 1000)
    state["elapsed_ms"] = max(0, elapsed_ms)
    eta_ms = None
    if state.get("running") and total and done and total > done:
        eta_ms = int(state["elapsed_ms"] * (total - done) / done)
    state["eta_ms"] = eta_ms
    state["current_item"] = state.get("current_item")
    return state


class AdoptManager:
    """One background adopt job per desktop app, all state in memory.

    Why a thread and not ``asyncio.to_thread``: the scan legitimately holds the
    portable DB lock for minutes, and the request handler must return
    immediately. Progress therefore lives in this object — ``/adopt/status``
    never opens the database, so it keeps answering while the DB is busy.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._cancel = threading.Event()
        self._state: dict = {
            "running": False, "library_id": None, "phase": "idle", "total": 0,
            "processed": 0, "adopted": 0, "updated": 0, "skipped": 0, "with_doi": 0,
            "without_doi": 0, "enriched": 0, "resolved_dois": 0, "corrupt": 0,
            "single_page": 0, "report_path": None, "error": None, "cancelled": False,
            "dry_run": False, "started_at": None, "finished_at": None,
        }

    def snapshot(self) -> dict:
        with self._lock:
            state = dict(self._state)
        return _with_derived_progress(state)

    def busy(self) -> bool:
        thread = self._thread
        return bool(thread is not None and thread.is_alive())

    def cancel(self) -> bool:
        if not self.busy():
            return False
        self._cancel.set()
        with self._lock:
            self._state["cancelled"] = True
        return True

    def start(self, portable_root: Path, library_id: str, *, enrich_bib: bool,
              resolve_doi: bool, enrich_only: bool, workers: int | None) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._cancel = threading.Event()
            self._state = {
                "running": True, "library_id": library_id,
                "phase": "B1" if enrich_only else "A", "total": 0, "processed": 0,
                "adopted": 0, "updated": 0, "skipped": 0, "with_doi": 0,
                "without_doi": 0, "enriched": 0, "resolved_dois": 0, "corrupt": 0,
                "single_page": 0, "report_path": None, "error": None,
                "cancelled": False, "dry_run": False,
                "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "finished_at": None,
            }
            cancel = self._cancel
            thread = threading.Thread(
                target=self._run, name="litman-adopt", daemon=True,
                args=(portable_root, library_id, enrich_bib, resolve_doi,
                      enrich_only, workers, cancel))
            self._thread = thread
            thread.start()
            return True

    def _on_progress(self, snapshot: dict) -> None:
        with self._lock:
            self._state.update(snapshot)

    def _run(self, portable_root: Path, library_id: str, enrich_bib: bool,
             resolve_doi: bool, enrich_only: bool, workers: int | None,
             cancel: threading.Event) -> None:
        from ..adoption import run_adoption
        from ..db import Database

        database = None
        # V3.1 Wave 9: an adoption scan is *not* a Stage-2 batch. Its own flag
        # lets read-only handlers open a mode=ro connection and keep browsing
        # while the scan walks 15k PDFs — and keeps the error message honest.
        db_access.set_adopt_busy(True)
        try:
            database = Database(portable_root)
            result = run_adoption(
                database, portable_root, library_id, workers=workers,
                enrich_bib=enrich_bib, resolve_doi=resolve_doi,
                enrich_only=enrich_only, cancel_event=cancel,
                on_progress=self._on_progress)
            with self._lock:
                self._state.update({
                    "adopted": result.get("adopted", self._state["adopted"]),
                    "updated": result.get("updated", self._state["updated"]),
                    "skipped": result.get("skipped", self._state["skipped"]),
                    "with_doi": result.get("with_doi", self._state["with_doi"]),
                    "without_doi": result.get("without_doi", self._state["without_doi"]),
                    "enriched": result.get("enriched", self._state["enriched"]),
                    "resolved_dois": result.get("resolved_dois",
                                                self._state["resolved_dois"]),
                    "corrupt": result.get("corrupt", self._state["corrupt"]),
                    "single_page": result.get("single_page", self._state["single_page"]),
                    "report_path": result.get("report_path", self._state["report_path"]),
                    "cancelled": bool(result.get("cancelled")),
                })
        except Exception as exc:  # noqa: BLE001 - the UI must show a code, not a traceback
            with self._lock:
                self._state["error"] = getattr(exc, "code", type(exc).__name__)
        finally:
            if database is not None:
                database.close()
            db_access.set_adopt_busy(False)
            with self._lock:
                self._state["running"] = False
                self._state["phase"] = "done"
                self._state["finished_at"] = datetime.now(
                    timezone.utc).isoformat(timespec="seconds")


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


def _library_exists(root_key: Path, library_id: str) -> bool:
    with db_access.short_db(root_key) as database:
        return database.get_library(library_id) is not None


async def _adopt_start(request: web.Request) -> web.Response:
    library_id = request.match_info["lib_id"]
    payload = await _read_json(request)
    workers = payload.get("workers")
    if workers is not None:
        workers = _int_or(workers, 0)
        if workers < 1 or workers > 12:
            return _json({"ok": False, "error": "E_ADOPT_WORKERS",
                          "detail": "workers must be 1..12"}, 400)
    manager: AdoptManager = request.app[ADOPT]
    if manager.busy() or db_access.any_batch_busy():
        return _json({"ok": False, "error": "E_ADOPT_BUSY",
                      "detail": "another batch already owns the database"}, 409)

    root_key: Path = request.app[ROOT]
    try:
        known = await asyncio.to_thread(_library_exists, root_key, library_id)
    except DatabaseError as exc:
        return _db_failure(exc)
    if not known:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING",
                      "detail": library_id}, 404)

    started = manager.start(
        root_key, library_id,
        enrich_bib=bool(payload.get("enrich_bib", False)),
        resolve_doi=bool(payload.get("resolve_doi", False)),
        enrich_only=bool(payload.get("enrich_only", False)),
        workers=workers)
    if not started:
        return _json({"ok": False, "error": "E_ADOPT_BUSY"}, 409)
    return _json({"ok": True, "started": True, "library_id": library_id,
                  "status": manager.snapshot()}, 202)


async def _adopt_status(request: web.Request) -> web.Response:
    manager: AdoptManager = request.app[ADOPT]
    return _json({"ok": True, **manager.snapshot()})


async def _adopt_cancel(request: web.Request) -> web.Response:
    manager: AdoptManager = request.app[ADOPT]
    return _json({"ok": True, "cancelled": manager.cancel(), "status": manager.snapshot()})


def add_routes(app: web.Application, portable_root: Path | str, *,
               opener: Callable[[str], None] | None = None) -> None:
    """Mount the M3 library endpoints. ``opener`` exists for offline tests."""
    app[ROOT] = Path(portable_root).expanduser().resolve()
    app[OPENER] = opener or default_opener
    app[ADOPT] = AdoptManager()
    router = app.router
    router.add_post("/api/libraries", _create_library)
    router.add_get("/api/libraries/adopt/status", _adopt_status)
    router.add_post("/api/libraries/adopt/cancel", _adopt_cancel)
    # Declared before the ``{lib_id}`` routes so the literal segment always wins.
    router.add_post("/api/libraries/plans/open", _plan_open)
    router.add_get("/api/libraries/{lib_id}/unindexed-probe", _unindexed_probe)
    router.add_post("/api/libraries/{lib_id}/adopt", _adopt_start)
    router.add_get("/api/libraries/{lib_id}/works", _library_works)
    router.add_get("/api/libraries/{lib_id}/browse", _browse)
    router.add_post("/api/libraries/{lib_id}/open-file", _open_file)
    router.add_post("/api/libraries/{lib_id}/open-dir", _open_dir)
    router.add_post("/api/libraries/{lib_id}/plan", _plan)
    # Declared after the literal ``/plan`` route: aiohttp matches in order, and
    # ``/plan/start`` is a longer path so the two can never shadow each other.
    router.add_post("/api/libraries/{lib_id}/plan/start", _plan_start)
    router.add_post("/api/libraries/{lib_id}/apply", _apply)
    router.add_post("/api/libraries/{lib_id}/apply/start", _apply_start)


__all__ = ["add_routes", "default_opener"]
