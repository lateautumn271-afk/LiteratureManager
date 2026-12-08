"""The background adoption scan: one job at a time, all state in memory.

Split out of ``library_api`` in Wave 13. ``/adopt/status`` never opens the
database, which is what keeps the progress panel answering while the scan holds
the portable DB lock for minutes. The counters are the same ones the scan has
always produced; ``_with_derived_progress`` adds the percentage, elapsed time
and ETA where the data is, instead of leaving every client to invent them.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from ..db import DatabaseError
from . import db_access
from .library_shared import (
    ADOPT,
    ROOT,
    _db_failure,
    _int_or,
    _json,
    _library_exists,
    _read_json,
)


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
            "openalex_quota_exhausted": False, "sources_used": {},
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
                "openalex_quota_exhausted": False, "sources_used": {},
            }
            cancel = self._cancel
            thread = threading.Thread(
                target=self._run, name="litman-adopt", daemon=True,
                args=(portable_root, library_id, enrich_bib, resolve_doi,
                      enrich_only, workers, cancel))
            self._thread = thread
            thread.start()
            return True

    #: ``running`` and ``finished_at`` are owned by :meth:`start` and by
    #: :meth:`_run`'s ``finally`` — never by a progress callback. Wave 13.1:
    #: Phase A's closing snapshot carries ``running=False`` (it has just
    #: finished *its* walk) and this used to adopt it verbatim, so the panel
    #: hid the bar mid-B1/B2 and unlocked a button that then answered
    #: ``409 E_ADOPT_BUSY``. A child phase may report counters; it may not
    #: declare the job over.
    _PROGRESS_IGNORED = frozenset({"running", "finished_at"})

    def _on_progress(self, snapshot: dict) -> None:
        with self._lock:
            self._state.update({key: value for key, value in snapshot.items()
                                if key not in self._PROGRESS_IGNORED})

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
                    "openalex_quota_exhausted": bool(
                        result.get("openalex_quota_exhausted", False)),
                    "sources_used": dict(result.get("sources_used") or {}),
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


def add_routes(app: web.Application) -> None:
    """Mount the adoption surface; called once by :func:`library_api.add_routes`."""
    router = app.router
    router.add_get("/api/libraries/adopt/status", _adopt_status)
    router.add_post("/api/libraries/adopt/cancel", _adopt_cancel)
    router.add_post("/api/libraries/{lib_id}/adopt", _adopt_start)
