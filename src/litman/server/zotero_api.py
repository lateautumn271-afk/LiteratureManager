"""The Zotero slice: status, launch, matches, export, push, missing-PDF loop.

Six Wave 17 endpoints plus three Wave 18 ones, one rule: **we never write Zotero's
state.** Most of them only read (status, match map, collections, missing-PDF scan);
one starts the app if the user asks; two hand data over the way Zotero itself
documents — a BibLaTeX/RIS file on disk, or a small batch to its own localhost
connector. The reverse direction (Wave 18) reads Zotero's attachment records and
queues the *missing* papers into our own download queue, through Wave 16's
``lm.candidates.v1`` importer rather than a second, parallel write path.

Every handler follows the same shape as the rest of the server: a short read-only
DB connection inside a worker thread, released before the (possibly slow) Zotero
work starts, so a 300 MB snapshot never holds our write lock.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from aiohttp import web

from ..db import DatabaseError
from ..integrations.zotero import (
    MAX_LIVE_PUSH_ITEMS,
    MAX_MISSING_ITEMS,
    MISSING_PDF_SOURCE,
    ZOTERO_ANCHOR,
    ZoteroError,
    ZoteroService,
    check_base_attachment_alignment,
    library_work_views,
    match_works_to_zotero,
    missing_items_to_candidates_payload,
)
from . import db_access
from .library_shared import OPENER, _db_failure, _json, _read_json, default_opener

#: The *only* URI shape we hand to the OS. A ``zotero://`` link is a protocol
#: launch, so the scheme, the path and the item key are all validated here — a
#: generic "open this URL" button would be a local-code-execution surface.
SELECT_URI_PREFIX = "zotero://select/library/items/"
_ITEM_KEY_RE = re.compile(r"^[A-Za-z0-9]{1,32}$")
#: ``web.AppKey`` ownership lives here so the shell can import it without a
#: circular import; ``app.py`` sets ``app[ZOTERO]`` in ``create_app``.
ZOTERO = web.AppKey("zotero", object)
ZOTERO_ROOT = web.AppKey("zotero_root", Path)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _library_root(database, library_id: str):
    """Registered root of one library, or ``None`` — never guess a path."""
    row = database.get_library(library_id)
    return Path(row["root_path"]).expanduser() if row else None


def _library_roots(root: Path) -> list:
    """Registered library roots — read-only, and an empty list is a valid answer."""
    try:
        with db_access.short_readonly_db(root) as database:
            rows = database._conn.execute(
                "SELECT root_path FROM libraries ORDER BY id").fetchall()
        return [str(row[0]) for row in rows if str(row[0] or "").strip()]
    except DatabaseError:
        return []


def _zotero_failure(exc: ZoteroError, *, busy_hint: bool = False) -> web.Response:
    status = 400
    if exc.code == "E_ZOTERO_NOT_FOUND":
        status = 404
    elif exc.code == "E_ZOTERO_NOT_RUNNING":
        status = 409
    elif exc.code in ("E_ZOTERO_SNAPSHOT", "E_ZOTERO_SQLITE"):
        status = 503
    payload = {"ok": False, "error": exc.code, "detail": exc.detail,
               "anchor": ZOTERO_ANCHOR}
    if busy_hint:
        payload["busy"] = exc.code == "E_ZOTERO_NOT_RUNNING"
    return _json(payload, status)


# --------------------------------------------------------------------------- #
# handlers
# --------------------------------------------------------------------------- #
async def _status(request: web.Request) -> web.Response:
    """``GET /api/zotero/status`` — detection + alignment, never an index copy."""
    service: ZoteroService = request.app[ZOTERO]
    root: Path = request.app[ZOTERO_ROOT]
    include_counts = str(request.query.get("include_counts") or "").strip() in (
        "1", "true", "yes", "all")

    def _run():
        status = service.detect()
        payload = status.to_dict()
        payload["alignment"] = check_base_attachment_alignment(status,
                                                               _library_roots(root))
        payload["anchor"] = ZOTERO_ANCHOR
        if include_counts:
            payload["counts"] = service.snapshot_counts()
        return payload

    try:
        payload = await asyncio.to_thread(_run)
    except ZoteroError as exc:
        return _zotero_failure(exc)
    return _json(dict(payload, ok=True))


async def _launch(request: web.Request) -> web.Response:
    """``POST /api/zotero/launch`` — start Zotero, or say it is already up."""
    service: ZoteroService = request.app[ZOTERO]
    try:
        result = await asyncio.to_thread(service.launch)
    except ZoteroError as exc:
        return _zotero_failure(exc)
    return _json(dict(result, ok=True, anchor=ZOTERO_ANCHOR))


async def _matches(request: web.Request) -> web.Response:
    """``GET /api/zotero/matches?library_id=…`` — ``{work_id: {item_key, …}}``."""
    service: ZoteroService = request.app[ZOTERO]
    root: Path = request.app[ZOTERO_ROOT]
    library_id = str(request.query.get("library_id") or "").strip()
    if not library_id:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING", "detail": ""}, 400)

    def _run():
        with db_access.short_readonly_db(root) as database:
            library_root = _library_root(database, library_id)
            works = (library_work_views(database, library_id, library_root)
                     if library_root is not None else [])
        # The lock is released before the index is read: a snapshot can take a
        # second on a big library and must not block a browse request.
        index = service.index()
        return {
            "library_id": library_id,
            "total_items": index.total,
            "index_source": index.source,
            "works_total": len(works),
            "matches": match_works_to_zotero(works, index),
        }

    try:
        payload = await asyncio.to_thread(_run)
    except ZoteroError as exc:
        return _zotero_failure(exc)
    except DatabaseError as exc:
        return _db_failure(exc)
    return _json(dict(payload, ok=True, anchor=ZOTERO_ANCHOR))


async def _export(request: web.Request) -> web.Response:
    """``POST /api/zotero/export`` — BibLaTeX / RIS file under ``reports/``."""
    service: ZoteroService = request.app[ZOTERO]
    root: Path = request.app[ZOTERO_ROOT]
    payload = await _read_json(request)
    library_id = str(payload.get("library_id") or "").strip()
    if not library_id:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING", "detail": ""}, 400)
    fmt = str(payload.get("format") or "bib").strip().casefold()
    incremental_only = payload.get("incremental_only", True)
    incremental_only = bool(incremental_only) if not isinstance(incremental_only, str) \
        else incremental_only.strip().casefold() not in ("0", "false", "no")
    raw_ids = payload.get("work_ids")
    work_ids = set()
    if isinstance(raw_ids, list):
        for value in raw_ids:
            try:
                work_ids.add(int(value))
            except (TypeError, ValueError):
                continue

    def _collect() -> list:
        with db_access.short_readonly_db(root) as database:
            library_root = _library_root(database, library_id)
            works = (library_work_views(database, library_id, library_root)
                     if library_root is not None else [])
        if work_ids:
            works = [work for work in works if int(work["work_id"]) in work_ids]
        return works

    try:
        works = await asyncio.to_thread(_collect)
        result = await asyncio.to_thread(
            service.export, works, library_id=library_id, fmt=fmt,
            incremental_only=incremental_only)
    except ZoteroError as exc:
        return _zotero_failure(exc)
    except DatabaseError as exc:
        return _db_failure(exc)
    result["output_dir"] = str(Path(result["output_path"]).parent)
    result["anchor"] = ZOTERO_ANCHOR
    return _json(result)


async def _push(request: web.Request) -> web.Response:
    """``POST /api/zotero/push`` — ≤ 50 works to a *running* Zotero."""
    service: ZoteroService = request.app[ZOTERO]
    root: Path = request.app[ZOTERO_ROOT]
    payload = await _read_json(request)
    library_id = str(payload.get("library_id") or "").strip()
    raw_ids = payload.get("work_ids")
    if not library_id:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING", "detail": ""}, 400)
    if not isinstance(raw_ids, list) or not raw_ids:
        return _json({"ok": False, "error": "E_ZOTERO_NO_SELECTION",
                      "detail": "work_ids 不能为空"}, 400)
    work_ids = set()
    for value in raw_ids:
        try:
            work_ids.add(int(value))
        except (TypeError, ValueError):
            continue
    if len(work_ids) > MAX_LIVE_PUSH_ITEMS:
        return _json({"ok": False, "error": "E_ZOTERO_PUSH_LIMIT",
                      "detail": "实时直推一次最多 %d 篇，请改用 BibLaTeX / RIS 导出"
                                % MAX_LIVE_PUSH_ITEMS}, 400)

    def _collect() -> list:
        with db_access.short_readonly_db(root) as database:
            library_root = _library_root(database, library_id)
            works = (library_work_views(database, library_id, library_root)
                     if library_root is not None else [])
        return [work for work in works if int(work["work_id"]) in work_ids]

    try:
        works = await asyncio.to_thread(_collect)
        result = await asyncio.to_thread(service.push, works)
    except ZoteroError as exc:
        return _zotero_failure(exc, busy_hint=True)
    except DatabaseError as exc:
        return _db_failure(exc)
    return _json(dict(result, ok=True, library_id=library_id, anchor=ZOTERO_ANCHOR))


async def _open_item(request: web.Request) -> web.Response:
    """``POST /api/zotero/open`` — hand one validated ``zotero://select/…`` to the OS."""
    payload = await _read_json(request)
    uri = str(payload.get("select_uri") or "").strip()
    key = uri[len(SELECT_URI_PREFIX):] if uri.startswith(SELECT_URI_PREFIX) else ""
    if not key or not _ITEM_KEY_RE.match(key):
        return _json({"ok": False, "error": "E_ZOTERO_BAD_URI",
                      "detail": "只接受 zotero://select/library/items/<KEY>"}, 400)
    opener = request.app[OPENER]
    try:
        await asyncio.to_thread(opener, uri)
    except Exception as exc:  # noqa: BLE001
        return _json({"ok": False, "error": "E_OPEN_FAILED", "detail": str(exc)}, 500)
    return _json({"ok": True, "uri": uri, "anchor": ZOTERO_ANCHOR})


# --------------------------------------------------------------------------- #
# Wave 18: the reverse direction — Zotero says what is missing, we queue it
# --------------------------------------------------------------------------- #
def _requested_limit(raw, fallback: int = MAX_MISSING_ITEMS) -> int:
    """Clamp ``limit`` to ``1 … MAX_MISSING_ITEMS``; junk means "the default"."""
    text = str(raw or "").strip()
    if not text:
        return fallback
    try:
        value = int(text)
    except (TypeError, ValueError):
        return fallback
    return max(1, min(value, MAX_MISSING_ITEMS))


def _collection_name(collections, key: str) -> str:
    for entry in collections or []:
        if str(entry.get("key") or "") == key:
            return str(entry.get("name") or "")
    return ""


async def _collections(request: web.Request) -> web.Response:
    """``GET /api/zotero/collections`` — the dropdown, and nothing else."""
    service: ZoteroService = request.app[ZOTERO]
    try:
        collections = await asyncio.to_thread(service.list_collections)
    except ZoteroError as exc:
        return _zotero_failure(exc)
    return _json({"ok": True, "total": len(collections), "collections": collections,
                  "read_only": True, "anchor": ZOTERO_ANCHOR})


async def _missing_pdfs(request: web.Request) -> web.Response:
    """``GET /api/zotero/missing-pdfs?collection=<key>&limit=<n>`` — read-only scan."""
    service: ZoteroService = request.app[ZOTERO]
    root: Path = request.app[ZOTERO_ROOT]
    collection_key = str(request.query.get("collection") or "").strip()
    limit = _requested_limit(request.query.get("limit"))

    def _run():
        payload = service.scan_missing_pdfs(collection_key or None, limit=limit)
        # Advisory only, and computed from files we already read: the audit says
        # whether a drive move would break the very links this scan just checked.
        payload["alignment"] = check_base_attachment_alignment(
            service.detect(probe=False), _library_roots(root))
        return payload

    try:
        payload = await asyncio.to_thread(_run)
    except ZoteroError as exc:
        return _zotero_failure(exc)
    except DatabaseError as exc:
        return _db_failure(exc)
    return _json(dict(payload, ok=True, anchor=ZOTERO_ANCHOR))


async def _import_missing(request: web.Request) -> web.Response:
    """``POST /api/zotero/import-missing`` — queue the scanned items as candidates.

    The scan is repeated here instead of trusting a browser-supplied item list:
    the client sends *keys*, and only keys that the read-only scan still reports as
    missing are imported. That keeps a stale tab from queueing papers whose PDFs
    arrived in the meantime.

    Written through Wave 16's importer, so identity, de-duplication and the
    metadata-only rule (no ``SUCCESS``, no file move — ADR-0002/0003) are the same
    as for an agent shortlist.
    """
    from ..discovery.candidates import (
        CandidateError, import_candidates_into_db, parse_candidates_payload,
    )

    service: ZoteroService = request.app[ZOTERO]
    root: Path = request.app[ZOTERO_ROOT]
    payload = await _read_json(request)
    library_id = str(payload.get("library_id") or "").strip()
    if not library_id:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING", "detail": ""}, 400)
    collection_key = str(payload.get("collection_key") or "").strip()
    raw_keys = payload.get("item_keys")
    item_keys: set = set()
    if isinstance(raw_keys, list):
        for value in raw_keys:
            text = str(value or "").strip()
            if text:
                item_keys.add(text)
    elif raw_keys not in (None, "", False):
        return _json({"ok": False, "error": "E_ZOTERO_BAD_SELECTION",
                      "detail": "item_keys 必须是字符串数组"}, 400)
    if len(item_keys) > MAX_MISSING_ITEMS:
        return _json({"ok": False, "error": "E_ZOTERO_IMPORT_LIMIT",
                      "detail": "一次最多导入 %d 条，请按分类缩小范围"
                                % MAX_MISSING_ITEMS}, 400)

    def _run():
        scan = service.scan_missing_pdfs(collection_key or None)
        selected = [item for item in scan["items"]
                    if not item_keys or item["item_key"] in item_keys]
        if not selected:
            raise ZoteroError(
                "E_ZOTERO_NO_SELECTION",
                "所选条目已不在缺 PDF 清单里（可能已补上），请重新扫描后再导入")
        candidates = missing_items_to_candidates_payload(
            selected, collection_name=_collection_name(scan["collections"],
                                                       collection_key))
        parsed = parse_candidates_payload(candidates)
        with db_access.short_db(root) as database:
            if database.get_library(library_id) is None:
                raise CandidateError("E_LIBRARY_MISSING", library_id)
            existing = sum(1 for item in parsed["items"]
                           if database.get_work_by_key(item["work_key"]))
            result = import_candidates_into_db(database, parsed, library_id)
        return {
            "library_id": library_id,
            "collection_key": collection_key,
            "source": MISSING_PDF_SOURCE,
            "scanned": scan["scanned"],
            "missing_total": scan["total"],
            "selected": len(selected),
            "imported": result["imported"],
            "skipped_existing": existing,
            "rejected": result["skipped"],
            "with_doi": result["with_doi"],
            "without_doi": result["without_doi"],
            "job_id": result["job_id"],
            "work_ids": result["work_ids"],
        }

    try:
        result = await asyncio.to_thread(_run)
    except ZoteroError as exc:
        return _zotero_failure(exc)
    except CandidateError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)
    except DatabaseError as exc:
        return _db_failure(exc)
    except Exception as exc:  # noqa: BLE001 - the UI needs a stable code
        return _json({"ok": False, "error": "E_ZOTERO_IMPORT_MISSING",
                      "detail": str(exc)}, 500)
    return _json(dict(result, ok=True, anchor=ZOTERO_ANCHOR))


# --------------------------------------------------------------------------- #
# mounting
# --------------------------------------------------------------------------- #
def add_routes(app: web.Application, portable_root: Path | str, *, opener=None) -> None:
    app[ZOTERO_ROOT] = Path(portable_root).expanduser().resolve()
    # Same slot the library slice uses; setting it here keeps protocol launches
    # injectable in tests even though this router is mounted first.
    app[OPENER] = opener or default_opener
    router = app.router
    router.add_get("/api/zotero/status", _status)
    router.add_post("/api/zotero/launch", _launch)
    router.add_get("/api/zotero/matches", _matches)
    router.add_post("/api/zotero/export", _export)
    router.add_post("/api/zotero/push", _push)
    router.add_post("/api/zotero/open", _open_item)
    router.add_get("/api/zotero/collections", _collections)
    router.add_get("/api/zotero/missing-pdfs", _missing_pdfs)
    router.add_post("/api/zotero/import-missing", _import_missing)
