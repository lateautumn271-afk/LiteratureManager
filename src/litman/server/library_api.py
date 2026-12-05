"""Library management, read-only browsing, PDF opening and two-phase plans.

V3.0-M3. Four rules, in the order they matter:

* **Every handler goes through :func:`db_access.short_db`.** The portable lock is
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

import json
import os
import re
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

LIBRARY_ID_RE = re.compile(r"^[a-z][a-z0-9._-]{0,39}$")
PLAN_KINDS = ("dedup", "organize")
WORK_STATES = ("all", "present", "missing")
DEFAULT_LIMIT = 100
MAX_LIMIT = 500

#: Injected by :func:`add_routes`; tests swap the opener so no reader is spawned.
OPENER = web.AppKey("library_opener", object)
ROOT = web.AppKey("library_root", Path)
ADOPT = web.AppKey("library_adopt", object)

#: The probe is a courtesy check, not a scan: 1.2 s / 2,000 paths, whichever
#: comes first. Opening a library page must never feel like a disk audit.
PROBE_BUDGET_SECONDS = 1.2
PROBE_MAX_PATHS = 2000
PROBE_SKIP_DIRS = frozenset({"_imported", "__pycache__", ".git", ".staging", "node_modules"})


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
    if code in ("E_TARGET_DRIFT", "E_OP_FAILED"):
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
    """One grouped read: works + their files, ``exists`` computed from the disk."""
    rows = database._conn.execute(
        "SELECT wf.work_id, w.id AS id, w.doi, w.title, w.first_author_family, w.kind,"
        " w.bib_json, f.id AS file_id, f.rel_path, f.size_bytes, f.sha256, f.tech_state,"
        " f.validator_version, wf.is_primary, wf.status"
        " FROM work_files wf JOIN works w ON w.id = wf.work_id"
        " JOIN files f ON f.id = wf.file_id"
        " WHERE wf.library_id = ? ORDER BY wf.work_id, wf.is_primary DESC, wf.id",
        (library_id,)).fetchall()

    grouped: dict = {}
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
        target = root / row["rel_path"]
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
    # Stable, human order: author → year → title, all case-insensitive. The
    # frontend never re-sorts, so paging and the on-screen order always agree.
    return sorted(
        grouped.values(),
        key=lambda item: (
            str(item.get("first_author_family") or "").casefold(),
            _year_key(item.get("year")),
            str(item.get("title") or "").casefold(),
        ))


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


async def _create_library(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    name = str(payload.get("name") or "").strip()
    raw_path = str(payload.get("path") or "").strip()
    if not name or not raw_path:
        return _json({"ok": False, "error": "E_LIBRARY_ARG",
                      "detail": "name and path are required"}, 400)
    try:
        root = Path(raw_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError):
        return _json({"ok": False, "error": "E_LIBRARY_PATH",
                      "detail": "path does not exist"}, 400)
    if not root.is_dir():
        return _json({"ok": False, "error": "E_LIBRARY_PATH",
                      "detail": "path is not a directory"}, 400)
    library_id = str(payload.get("id") or "").strip().casefold() or _library_id_from(name)
    if not LIBRARY_ID_RE.match(library_id):
        return _json({"ok": False, "error": "E_LIBRARY_ID", "detail": library_id}, 400)

    root_key: Path = request.app[ROOT]
    try:
        with db_access.short_db(root_key) as database:
            library = database.register_library(library_id, name, str(root))
    except DatabaseError as exc:
        if exc.code == "E_LIBRARY_DUPLICATE":
            return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 409)
        return _db_failure(exc)
    return _json({"ok": True, "library": library}, 201)


async def _library_works(request: web.Request) -> web.Response:
    library_id = request.match_info["lib_id"]
    query = (request.query.get("q") or "").strip().casefold()
    state = (request.query.get("state") or "all").strip().casefold()
    if state not in WORK_STATES:
        return _json({"ok": False, "error": "E_WORK_STATE", "detail": state}, 400)
    limit = max(1, min(MAX_LIMIT, _int_or(request.query.get("limit"), DEFAULT_LIMIT)))
    offset = max(0, _int_or(request.query.get("offset"), 0))

    root_key: Path = request.app[ROOT]
    try:
        with db_access.short_db(root_key) as database:
            library = database.get_library(library_id)
            if library is None:
                return _json({"ok": False, "error": "E_LIBRARY_MISSING",
                              "detail": library_id}, 404)
            entries = _work_rows(database, library_id, Path(library["root_path"]))
            counts = {
                "works": len(entries),
                "files": sum(len(entry["files"]) for entry in entries),
                "missing": sum(1 for entry in entries if not _entry_present(entry)),
            }
    except DatabaseError as exc:
        return _db_failure(exc)

    filtered = [entry for entry in entries if _matches(entry, query)]
    if state == "present":
        filtered = [entry for entry in filtered if _entry_present(entry)]
    elif state == "missing":
        filtered = [entry for entry in filtered if not _entry_present(entry)]
    page = filtered[offset:offset + limit]
    return _json({"ok": True, "library": library, "total": len(filtered),
                  "counts": counts, "limit": limit, "offset": offset,
                  "items": page})


async def _open_file(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    rel_path = str(payload.get("rel_path") or "").strip().replace("\\", "/")
    if not rel_path:
        return _json({"ok": False, "error": "E_PATH_REQUIRED"}, 400)

    root_key: Path = request.app[ROOT]
    try:
        with db_access.short_db(root_key) as database:
            library = database.get_library(request.match_info["lib_id"])
    except DatabaseError as exc:
        return _db_failure(exc)
    if library is None:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING"}, 404)

    library_root = Path(library["root_path"]).resolve()
    candidate = Path(rel_path)
    if candidate.is_absolute() or rel_path.startswith("..") or "/../" in rel_path:
        return _json({"ok": False, "error": "E_PATH_ESCAPE", "detail": rel_path}, 403)
    try:
        target = (library_root / candidate).resolve()
    except (OSError, RuntimeError):
        return _json({"ok": False, "error": "E_PATH_INVALID", "detail": rel_path}, 400)
    if target != library_root and library_root not in target.parents:
        return _json({"ok": False, "error": "E_PATH_ESCAPE", "detail": rel_path}, 403)
    if target.suffix.casefold() != ".pdf":
        return _json({"ok": False, "error": "E_NOT_PDF", "detail": target.name}, 400)
    if not target.is_file():
        return _json({"ok": False, "error": "E_FILE_MISSING", "detail": str(target)}, 404)

    opener: Callable[[str], None] = request.app[OPENER]
    try:
        opener(str(target))
    except (OSError, RuntimeError) as exc:
        return _json({"ok": False, "error": "E_OPEN_FILE", "detail": str(exc),
                      "path": str(target)}, 500)
    return _json({"ok": True, "path": str(target), "rel_path": rel_path})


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


def _file_index(database, library_id: str) -> dict:
    """``rel_path`` -> bibliographic hint, used to mark already-archived PDFs."""
    rows = database._conn.execute(
        "SELECT f.rel_path, wf.work_id, w.doi, w.title, w.bib_json"
        " FROM work_files wf JOIN works w ON w.id = wf.work_id"
        " JOIN files f ON f.id = wf.file_id"
        " WHERE wf.library_id = ?", (library_id,)).fetchall()
    index: dict = {}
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
    return index


def _dir_error(code: str, detail: str) -> web.Response:
    status = 403 if code == "E_PATH_ESCAPE" else 400
    return _json({"ok": False, "error": code, "detail": detail}, status)


async def _browse(request: web.Request) -> web.Response:
    """Single-level listing. Never recursive: one ``os.scandir`` per request."""
    library_id = request.match_info["lib_id"]
    root_key: Path = request.app[ROOT]
    try:
        with db_access.short_db(root_key) as database:
            library = database.get_library(library_id)
            if library is None:
                return _json({"ok": False, "error": "E_LIBRARY_MISSING",
                              "detail": library_id}, 404)
            index = _file_index(database, library_id)
    except DatabaseError as exc:
        return _db_failure(exc)

    library_root = Path(library["root_path"]).resolve()
    rel_path, target, error = _resolve_relative_dir(library_root, request.query.get("path"))
    if error:
        return _dir_error(error, request.query.get("path") or "")
    if not target.is_dir():
        return _json({"ok": False, "error": "E_DIR_MISSING", "detail": rel_path}, 404)

    dirs, files = [], []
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
                hint = index.get(child_rel, {})
                files.append({
                    "name": entry.name,
                    "rel_path": child_rel,
                    "size_bytes": size,
                    "indexed": bool(hint),
                    "work_id": hint.get("work_id"),
                    "doi": hint.get("doi"),
                    "title": hint.get("title"),
                    "year": hint.get("year"),
                })
    except OSError as exc:
        return _json({"ok": False, "error": "E_DIR_MISSING", "detail": str(exc)}, 404)

    dirs.sort(key=lambda item: item["name"].casefold())
    files.sort(key=lambda item: item["name"].casefold())

    breadcrumbs = [{"name": "库根", "rel_path": ""}]
    walked = []
    for part in [part for part in rel_path.split("/") if part]:
        walked.append(part)
        breadcrumbs.append({"name": part, "rel_path": "/".join(walked)})

    return _json({
        "ok": True,
        "library_id": library_id,
        "root_path": str(library_root),
        "rel_path": rel_path,
        "breadcrumbs": breadcrumbs,
        "dirs": dirs,
        "files": files,
    })


async def _open_dir(request: web.Request) -> web.Response:
    """Open the library root (or a subdirectory) in the OS file manager."""
    payload = await _read_json(request)
    root_key: Path = request.app[ROOT]
    try:
        with db_access.short_db(root_key) as database:
            library = database.get_library(request.match_info["lib_id"])
    except DatabaseError as exc:
        return _db_failure(exc)
    if library is None:
        return _json({"ok": False, "error": "E_LIBRARY_MISSING"}, 404)

    library_root = Path(library["root_path"]).resolve()
    rel_path, target, error = _resolve_relative_dir(library_root, payload.get("rel_path"))
    if error:
        return _dir_error(error, str(payload.get("rel_path") or ""))
    if not target.is_dir():
        return _json({"ok": False, "error": "E_DIR_MISSING", "detail": rel_path}, 404)

    opener: Callable[[str], None] = request.app[OPENER]
    try:
        opener(str(target))
    except (OSError, RuntimeError) as exc:
        return _json({"ok": False, "error": "E_OPEN_DIR", "detail": str(exc),
                      "path": str(target)}, 500)
    return _json({"ok": True, "path": str(target), "rel_path": rel_path})


async def _plan(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    kind = str(payload.get("kind") or "").strip().casefold()
    if kind not in PLAN_KINDS:
        return _json({"ok": False, "error": "E_PLAN_KIND", "detail": kind}, 400)
    library_id = request.match_info["lib_id"]
    recursive = bool(payload.get("recursive", False))

    root_key: Path = request.app[ROOT]
    try:
        with db_access.short_db(root_key) as database:
            if database.get_library(library_id) is None:
                return _json({"ok": False, "error": "E_LIBRARY_MISSING",
                              "detail": library_id}, 404)
            if kind == "dedup":
                plan = plan_dedup(database, library_id)
            else:
                plan = plan_organize(database, library_id, recursive=recursive)
    except DatabaseError as exc:
        return _db_failure(exc)
    except PlanError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

    paths = init_portable_root(root_key)
    plan_dir = paths.temp / "ui_plans"
    plan_dir.mkdir(parents=True, exist_ok=True)
    plan_path = planner_mod.write_plan(
        plan, plan_dir / ("%s.json" % plan["plan_sha256"][:16]))

    return _json({
        "ok": True,
        "kind": kind,
        "library_id": library_id,
        "plan_sha256": plan["plan_sha256"],
        "plan_path": str(plan_path),
        "summary": plan.get("summary", {}),
        "review_required": plan.get("review_required", []),
        "actions": plan.get("actions", []),
        "recursive": bool(plan.get("recursive")),
    })


async def _apply(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    plan_sha = str(payload.get("plan_sha256") or "").strip().lower()
    summary = str(payload.get("confirm_summary") or "").strip()
    if len(plan_sha) != 64 or any(ch not in "0123456789abcdef" for ch in plan_sha):
        return _json({"ok": False, "error": "E_PLAN_DIGEST"}, 400)
    # ADR-0003: a blank summary means nobody looked at the plan.
    if not summary:
        return _json({"ok": False, "error": "E_APPROVAL_REQUIRED",
                      "detail": "confirm_summary must describe what the operator approved"}, 400)

    library_id = request.match_info["lib_id"]
    root_key: Path = request.app[ROOT]
    paths = init_portable_root(root_key)
    plan_path = paths.temp / "ui_plans" / ("%s.json" % plan_sha[:16])
    if not plan_path.is_file():
        return _json({"ok": False, "error": "E_PLAN_MISSING", "detail": plan_sha}, 400)
    try:
        plan = planner_mod.read_plan(plan_path)
    except (OSError, ValueError, PlanError) as exc:
        code = getattr(exc, "code", "E_PLAN_INVALID")
        return _json({"ok": False, "error": code, "detail": str(exc)}, 400)
    if plan.get("library_id") != library_id:
        return _json({"ok": False, "error": "E_PLAN_LIBRARY_MISMATCH",
                      "detail": library_id}, 400)
    if plan.get("plan_sha256") != plan_sha:
        return _json({"ok": False, "error": "E_PLAN_DIGEST"}, 400)

    try:
        with db_access.short_db(root_key) as database:
            if database.get_library(library_id) is None:
                return _json({"ok": False, "error": "E_LIBRARY_MISSING",
                              "detail": library_id}, 404)
            approval = database.record_plan_approval(plan_sha, library_id, summary)
            result = apply_plan(database, plan, approval["approval_id"])
    except DatabaseError as exc:
        return _db_failure(exc)
    except PlanError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail,
                      "plan_sha256": plan_sha}, _plan_error_status(exc.code))
    finally:
        # Single-use by construction: the approval was consumed either way.
        try:
            plan_path.unlink(missing_ok=True)
        except OSError:
            pass

    return _json({"ok": True, "approval_id": approval["approval_id"],
                  "expires_at": approval["expires_at"],
                  "plan_sha256": plan_sha, "kind": plan.get("kind"),
                  "applied": result["executed"], "count": result["count"],
                  "summary": plan.get("summary", {})})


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
            return dict(self._state)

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
        # A long batch owns the portable lock: tell short-lived readers to fail
        # fast instead of trying to open a second connection in this process.
        db_access.set_stage2_busy(True)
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
            db_access.set_stage2_busy(False)
            with self._lock:
                self._state["running"] = False
                self._state["phase"] = "done"
                self._state["finished_at"] = datetime.now(
                    timezone.utc).isoformat(timespec="seconds")


async def _unindexed_probe(request: web.Request) -> web.Response:
    """Cheap "are there PDFs on disk that the DB has never seen?" check."""
    library_id = request.match_info["lib_id"]
    root_key: Path = request.app[ROOT]
    try:
        with db_access.short_db(root_key) as database:
            library = database.get_library(library_id)
            if library is None:
                return _json({"ok": False, "error": "E_LIBRARY_MISSING",
                              "detail": library_id}, 404)
            rows = database._conn.execute(
                "SELECT rel_path FROM files WHERE library_id = ?", (library_id,)
            ).fetchall()
    except DatabaseError as exc:
        return _db_failure(exc)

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

    return _json({"ok": True, "library_id": library_id, "indexed_files": len(indexed),
                  "disk_pdfs_sampled": pdfs_seen, "truncated": truncated,
                  "has_unindexed": has_unindexed})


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
    if manager.busy() or db_access.stage2_busy():
        return _json({"ok": False, "error": "E_ADOPT_BUSY",
                      "detail": "another batch already owns the database"}, 409)

    root_key: Path = request.app[ROOT]
    try:
        with db_access.short_db(root_key) as database:
            if database.get_library(library_id) is None:
                return _json({"ok": False, "error": "E_LIBRARY_MISSING",
                              "detail": library_id}, 404)
    except DatabaseError as exc:
        return _db_failure(exc)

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
    router.add_get("/api/libraries/{lib_id}/unindexed-probe", _unindexed_probe)
    router.add_post("/api/libraries/{lib_id}/adopt", _adopt_start)
    router.add_get("/api/libraries/{lib_id}/works", _library_works)
    router.add_get("/api/libraries/{lib_id}/browse", _browse)
    router.add_post("/api/libraries/{lib_id}/open-file", _open_file)
    router.add_post("/api/libraries/{lib_id}/open-dir", _open_dir)
    router.add_post("/api/libraries/{lib_id}/plan", _plan)
    router.add_post("/api/libraries/{lib_id}/apply", _apply)


__all__ = ["add_routes", "default_opener"]
