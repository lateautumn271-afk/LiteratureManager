"""The Zotero slice: status, launch, matches, export, push (V3.3 Wave 17).

Five endpoints, one rule: **we never write Zotero's state.** Two of them only read
(the status probe and the match map), one starts the app if the user asks, and the
two that hand data over do it the way Zotero itself documents — a BibLaTeX/RIS file
on disk, or a small batch to its own localhost connector.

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
    ZOTERO_ANCHOR,
    ZoteroError,
    ZoteroService,
    check_base_attachment_alignment,
    library_work_views,
    match_works_to_zotero,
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
