"""Phase A — in-place scan of a registered library, then Phase B orchestration.

Hard rule: **nothing inside the library directory is ever written.** No move, no
rename, no overwrite, no delete. The only writes are ``litman.sqlite3`` rows and
one JSON health report under ``<portable_root>/reports/``.

Concurrency model: worker threads do the read-only work (SHA-256, PyMuPDF probe,
identity extraction); the main thread owns every SQLite write and commits once
per batch, so a crash loses at most the batch in flight and a re-run picks up
exactly where it stopped.
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..db import DatabaseError
from ..portable import init_portable_root
from .extract import PROBE_VERSION, PdfProbe, identify, probe_pdf, sha256_of

BATCH_SIZE = 100
MAX_REPORT_ITEMS = 50
MAX_IO_WINDOW = 4

#: How many directory entries may pass between two ``phase="walk"`` reports.
WALK_REPORT_EVERY = 50

SKIP_DIR_NAMES = frozenset({
    ".git", ".hg", ".svn", "__pycache__", "_imported", ".staging", ".trash",
    "_trash", ".tmp", "node_modules",
})

REPORT_LISTS = ("corrupt", "single_page", "image_scan", "duplicate_sha256_groups")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _norm(path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _same_or_inside(path: Path, root: Path) -> bool:
    child, parent = _norm(path), _norm(root)
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _rel_posix(path: Path, root: Path) -> str:
    return os.path.relpath(str(path), str(root)).replace("\\", "/")


@dataclass
class AdoptOptions:
    workers: int | None = None
    limit: int | None = None
    dry_run: bool = False
    write_report: bool = True
    cancel_event: threading.Event | None = None
    on_progress: Callable[[dict], None] | None = None

    def worker_count(self) -> int:
        if self.workers is None:
            return max(1, min(6, os.cpu_count() or 4))
        try:
            value = int(self.workers)
        except (TypeError, ValueError):
            value = 6
        return max(1, min(12, value))


@dataclass
class _Candidate:
    path: Path
    rel_path: str
    size_bytes: int
    mtime_ns: int


@dataclass
class _Totals:
    total_pdfs: int = 0
    adopted: int = 0
    updated: int = 0
    skipped: int = 0
    with_doi: int = 0
    without_doi: int = 0
    corrupt: int = 0
    single_page: int = 0
    image_scan: int = 0
    ignored_non_pdf: int = 0
    ignored_part_files: int = 0
    details: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# walking
# --------------------------------------------------------------------------- #


def _walk_library(root: Path, excluded: list[Path], *, on_progress=None,
                  cancel_event=None) -> tuple[list[_Candidate], dict, int]:
    """Depth-first, symlink-free walk. Returns ``(pdfs, extension_counts, part)``.

    Hidden/internal directories and every *other* registered library root are
    pruned: a parent library must not re-index a child library's files, and
    ``.git``/``__pycache__``/``_imported`` are never literature.

    Wave 12: reports ``phase="walk"`` every :data:`WALK_REPORT_EVERY` entries and
    stops early when ``cancel_event`` is set. Before this the UI sat at ``0/0``
    for the whole walk on a cold 15k library, which is indistinguishable from a
    hang — and the walk is the phase that happens *before* there is a total.
    """
    found: list[_Candidate] = []
    ignored: dict = {}
    part_files = 0
    stack = [root]
    scanned = 0

    def note(path: Path) -> None:
        nonlocal scanned
        scanned += 1
        if on_progress is not None and scanned % WALK_REPORT_EVERY == 0:
            try:
                on_progress({"phase": "walk", "done": scanned, "total": 0,
                             "current_item": path.name})
            except Exception:  # noqa: BLE001 - a UI callback must never break a scan
                pass

    while stack:
        if cancel_event is not None and cancel_event.is_set():
            break
        current = stack.pop()
        try:
            with os.scandir(current) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name.casefold())
        except OSError:
            continue
        for entry in entries:
            try:
                note(Path(entry.path))
                if entry.is_dir(follow_symlinks=False):
                    name = entry.name
                    if name.startswith(".") or name.casefold() in SKIP_DIR_NAMES:
                        continue
                    child = Path(entry.path)
                    if any(_same_or_inside(child, other) for other in excluded):
                        continue
                    stack.append(child)
                    continue
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                suffix = Path(entry.name).suffix.casefold()
                if suffix == ".pdf":
                    stat = entry.stat(follow_symlinks=False)
                    found.append(_Candidate(
                        path=Path(entry.path),
                        rel_path=_rel_posix(Path(entry.path), root),
                        size_bytes=int(stat.st_size),
                        mtime_ns=int(stat.st_mtime_ns),
                    ))
                    continue
                if suffix == ".part":
                    part_files += 1
                    ignored[".part"] = ignored.get(".part", 0) + 1
                    continue
                key = suffix or "(none)"
                ignored[key] = ignored.get(key, 0) + 1
            except OSError:
                continue
    found.sort(key=lambda item: item.rel_path.casefold())
    return found, ignored, part_files


# --------------------------------------------------------------------------- #
# worker
# --------------------------------------------------------------------------- #


def _probe_from_cache(path: Path, size: int, sha: str, cached: dict) -> PdfProbe | None:
    if not cached:
        return None
    try:
        return PdfProbe(
            path=str(path),
            size_bytes=size,
            sha256=sha,
            page_count=int(cached["page_count"]),
            has_text_layer=bool(cached["has_text_layer"]),
            is_image_scan=bool(cached["is_image_scan"]),
            corrupt=str(cached["status"]).upper() == "CORRUPT",
            metadata=dict(cached.get("metadata") or {}),
            front_text=str(cached.get("text_sample") or ""),
            detail="cached",
        )
    except (KeyError, TypeError, ValueError):
        return None


def _analyze(candidate: _Candidate, cache: dict, library_root: str) -> dict:
    """Read-only worker body. Never raises: a broken file is data, not a crash."""
    try:
        digest = sha256_of(candidate.path)
    except OSError as exc:
        probe = PdfProbe(path=str(candidate.path), size_bytes=candidate.size_bytes,
                         corrupt=True, detail=type(exc).__name__)
        return {"candidate": candidate, "probe": probe, "identity": None,
                "error": type(exc).__name__}

    probe = _probe_from_cache(candidate.path, candidate.size_bytes, digest,
                              cache.get(digest))
    if probe is None:
        probe = probe_pdf(candidate.path)
        probe.size_bytes = probe.size_bytes or candidate.size_bytes
        probe.sha256 = probe.sha256 or digest
    identity = identify(candidate.path, probe)
    identity.evidence["rel_path"] = candidate.rel_path
    identity.evidence["library_root"] = library_root
    return {"candidate": candidate, "probe": probe, "identity": identity, "error": None}


# --------------------------------------------------------------------------- #
# Phase A
# --------------------------------------------------------------------------- #


def _load_snapshot(db, library_id: str) -> dict:
    rows = db._conn.execute(
        "SELECT id, rel_path, size_bytes, mtime_ns, sha256, tech_state FROM files"
        " WHERE library_id = ?", (library_id,)).fetchall()
    return {
        str(row["rel_path"]).replace("\\", "/"): {
            "id": int(row["id"]), "size_bytes": int(row["size_bytes"] or 0),
            "mtime_ns": int(row["mtime_ns"] or 0), "sha256": row["sha256"],
            "tech_state": row["tech_state"],
        } for row in rows
    }


def _load_links(db, library_id: str) -> dict:
    rows = db._conn.execute(
        "SELECT file_id, work_id FROM work_files WHERE library_id = ?", (library_id,)
    ).fetchall()
    return {int(row["file_id"]): int(row["work_id"]) for row in rows}


def _load_cache(db) -> dict:
    rows = db._conn.execute(
        "SELECT sha256, status, page_count, has_text_layer, is_image_scan,"
        " metadata_json, text_sample FROM validation_cache WHERE validator_version = ?",
        (PROBE_VERSION,)).fetchall()
    cache = {}
    for row in rows:
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except (TypeError, ValueError):
            metadata = {}
        cache[str(row["sha256"])] = {
            "status": row["status"], "page_count": int(row["page_count"] or 0),
            "has_text_layer": bool(row["has_text_layer"]),
            "is_image_scan": bool(row["is_image_scan"]),
            "metadata": metadata if isinstance(metadata, dict) else {},
            "text_sample": row["text_sample"] or "",
        }
    return cache


def _export_details(items: list, key: str) -> dict:
    return {"count": len(items), "truncated": len(items) > MAX_REPORT_ITEMS,
            key: items[:MAX_REPORT_ITEMS]}


def _write_report(paths, library: dict, totals: _Totals, started_at: str,
                  cancelled: bool) -> str:
    report = {
        "schema": "lm.adopt.report.v1",
        "generated_at": _utc_now(),
        "started_at": started_at,
        "cancelled": bool(cancelled),
        "library": {"id": library.get("id"), "name": library.get("name"),
                    "root_path": library.get("root_path")},
        "summary": {
            "total_pdfs": totals.total_pdfs,
            "adopted": totals.adopted,
            "updated": totals.updated,
            "skipped": totals.skipped,
            "with_doi": totals.with_doi,
            "without_doi": totals.without_doi,
            "corrupt": totals.corrupt,
            "single_page": totals.single_page,
            "image_scan": totals.image_scan,
            "duplicate_sha256_groups": len(totals.details.get("duplicate_sha256_groups") or []),
            "ignored_non_pdf": totals.ignored_non_pdf,
            "ignored_part_files": totals.ignored_part_files,
        },
        "ignored_extensions": totals.details.get("ignored_extensions", {}),
        "corrupt_files": _export_details(totals.details.get("corrupt") or [], "files"),
        "single_page_files": _export_details(totals.details.get("single_page") or [], "files"),
        "image_scan_files": _export_details(totals.details.get("image_scan") or [], "files"),
        "duplicate_sha256_groups": _export_details(
            totals.details.get("duplicate_sha256_groups") or [], "groups"),
        "note": "Read-only health report. No file inside the library was created, "
                "modified, moved, renamed or deleted.",
    }
    paths.reports.mkdir(parents=True, exist_ok=True)
    target = paths.reports / ("adopt_%s_%s.json" % (library.get("id"), _stamp()))
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(target)


def _update_work_basics(conn, work_id: int, identity, stamp: str) -> None:
    """Fill blanks only — never overwrite a better identity with a coarser one."""
    conn.execute(
        "UPDATE works SET title = COALESCE(title, ?),"
        " first_author_family = COALESCE(first_author_family, ?), updated_at = ?"
        " WHERE id = ?",
        (identity.title, identity.first_author_family, stamp, work_id))


def _record_mismatch(conn, work_id: int, identity, stamp: str) -> None:
    """Keep a Stage-A refusal visible on the work itself, not only in the log.

    ``_update_work_basics`` already fills blanks only, so a conflicting
    bibliography could never overwrite a good identity. This adds the *reason* to
    ``bib_json`` so the inspection pass and the review list can find the file
    again instead of trusting a buried report.
    """
    detail = identity.evidence.get("metadata_mismatch")
    if not detail:
        return
    row = conn.execute("SELECT bib_json FROM works WHERE id = ?", (work_id,)).fetchone()
    if row is None:
        return
    try:
        bib = json.loads(row["bib_json"]) if row["bib_json"] else {}
    except ValueError:
        bib = {}
    bib["adopt_metadata_mismatch"] = True
    bib["adopt_metadata_mismatch_detail"] = detail
    conn.execute("UPDATE works SET bib_json = ?, updated_at = ? WHERE id = ?",
                 (json.dumps(bib, ensure_ascii=False, sort_keys=True), stamp, work_id))


def _record_evidence(conn, work_id: int, identity, stamp: str) -> None:
    payload = dict(identity.evidence)
    payload.setdefault("adopt_method", identity.method)
    conn.execute(
        "INSERT INTO identity_evidence (work_id, method, evidence_json, created_at)"
        " VALUES (?, ?, ?, ?)",
        (work_id, identity.evidence_method,
         json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str), stamp))


def adopt_library(db, portable_root: Path | str, library_id: str,
                  options: AdoptOptions | None = None) -> dict:
    """Index every un-indexed PDF under ``library.root_path``. Read-only on disk."""
    options = options or AdoptOptions()
    library = db.get_library(library_id)
    if library is None:
        raise DatabaseError("E_LIBRARY_MISSING", library_id)
    root = Path(library["root_path"]).expanduser()
    if not root.is_dir():
        raise DatabaseError("E_LIBRARY_ROOT", str(root))
    root = root.resolve()

    started_at = _utc_now()
    clock = time.monotonic()
    cancel = options.cancel_event or threading.Event()
    emit = options.on_progress
    totals = _Totals(details={})
    state = {
        "running": True, "library_id": library_id, "phase": "A",
        "total": 0, "processed": 0, "adopted": 0, "updated": 0, "skipped": 0,
        "with_doi": 0, "without_doi": 0, "enriched": 0, "resolved_dois": 0,
        "corrupt": 0, "single_page": 0, "report_path": None,
        "error": None, "cancelled": False, "dry_run": bool(options.dry_run),
        "workers": options.worker_count(), "started_at": started_at,
    }

    def publish() -> None:
        if emit is None:
            return
        payload = dict(state)
        payload["image_scan"] = totals.image_scan
        payload["ignored_non_pdf"] = totals.ignored_non_pdf
        payload["ignored_part_files"] = totals.ignored_part_files
        try:
            emit(payload)
        except Exception:  # noqa: BLE001 - a UI callback must never break a scan
            pass

    excluded = [Path(other["root_path"]) for other in db.list_libraries()
                if other["id"] != library_id]

    def publish_walk(payload: dict) -> None:
        """The walk has no denominator yet, so it reports a scanned count."""
        state["phase"] = payload.get("phase") or "walk"
        state["scanned"] = int(payload.get("done") or 0)
        if payload.get("current_item"):
            state["current_item"] = payload["current_item"]
        publish()

    state["phase"] = "walk"
    state["current_item"] = None
    publish()
    candidates, ignored_ext, part_files = _walk_library(
        root, excluded, on_progress=publish_walk, cancel_event=cancel)
    totals.ignored_non_pdf = sum(ignored_ext.values()) - ignored_ext.get(".part", 0)
    totals.ignored_part_files = part_files
    totals.details["ignored_extensions"] = ignored_ext
    totals.total_pdfs = len(candidates)
    state["phase"] = "A"
    state["total_pdfs"] = len(candidates)
    if cancel.is_set():
        # A cancelled walk is not a partial library: index nothing, say so.
        state.update(running=False, processed=0, total=0, cancelled=True,
                     duration_ms=int((time.monotonic() - clock) * 1000))
        publish()
        return {"ok": True, "library_id": library_id, "total_pdfs": len(candidates),
                "processed": 0, "adopted": 0, "updated": 0, "skipped": 0, "with_doi": 0,
                "without_doi": 0, "corrupt": 0, "single_page": 0, "image_scan": 0,
                "duplicate_sha256_groups": 0, "ignored_non_pdf": totals.ignored_non_pdf,
                "ignored_part_files": part_files, "ignored_extensions": ignored_ext,
                "report_path": None, "cancelled": True, "dry_run": bool(options.dry_run),
                "workers": options.worker_count(),
                "duration_ms": state["duration_ms"], "files_touched": 0}
    publish()

    snapshot = _load_snapshot(db, library_id)
    links = _load_links(db, library_id)
    cache = _load_cache(db)

    pending: list[_Candidate] = []
    known_shas = {rel: row["sha256"] for rel, row in snapshot.items() if row["sha256"]}
    for candidate in candidates:
        existing = snapshot.get(candidate.rel_path)
        if (existing is not None
                and existing["size_bytes"] == candidate.size_bytes
                and existing["mtime_ns"] == candidate.mtime_ns
                and existing["tech_state"] not in ("UNKNOWN", "")
                and existing["id"] in links):
            totals.skipped += 1
            continue
        pending.append(candidate)
    if options.limit is not None:
        pending = pending[:max(0, int(options.limit))]

    state["total"] = len(pending)
    state["skipped"] = totals.skipped
    publish()

    def commit(buffer: list) -> None:
        stamp = _utc_now()
        with db.tx() as conn:
            for item in buffer:
                candidate = item["candidate"]
                probe = item["probe"]
                identity = item["identity"]
                existing = snapshot.get(candidate.rel_path)
                file_id = None
                if existing is not None:
                    file_id = existing["id"]
                    conn.execute(
                        "UPDATE files SET size_bytes = ?, mtime_ns = ?, sha256 = ?,"
                        " tech_state = ?, validator_version = ?, validated_at = ?"
                        " WHERE id = ?",
                        (candidate.size_bytes, candidate.mtime_ns, probe.sha256,
                         probe.tech_state, PROBE_VERSION, stamp, file_id))
                    totals.updated += 1
                else:
                    cursor = conn.execute(
                        "INSERT INTO files (library_id, rel_path, size_bytes, mtime_ns,"
                        " sha256, tech_state, validator_version, validated_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (library_id, candidate.rel_path, candidate.size_bytes,
                         candidate.mtime_ns, probe.sha256, probe.tech_state,
                         PROBE_VERSION, stamp))
                    file_id = int(cursor.lastrowid)
                    totals.adopted += 1
                    snapshot[candidate.rel_path] = {
                        "id": file_id, "size_bytes": candidate.size_bytes,
                        "mtime_ns": candidate.mtime_ns, "sha256": probe.sha256,
                        "tech_state": probe.tech_state,
                    }

                if probe.sha256:
                    conn.execute(
                        "INSERT OR REPLACE INTO validation_cache (sha256, validator_version,"
                        " status, page_count, has_text_layer, is_image_scan, anomalies_json,"
                        " metadata_json, text_sample, checked_at)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (probe.sha256, PROBE_VERSION, probe.tech_state, probe.page_count,
                         int(bool(probe.has_text_layer)), int(bool(probe.is_image_scan)),
                         json.dumps([] if not probe.corrupt else [probe.detail or "CORRUPT"]),
                         json.dumps(probe.metadata or {}, ensure_ascii=False, sort_keys=True),
                         # Wave 6: the 5,000-char front-matter sample turned a
                         # 6 MB database into 112 MB for 15k PDFs. Phase A only
                         # ever reads status/page_count/flags/metadata back, so
                         # the text column is written empty on purpose.
                         "", stamp))

                if identity is None:
                    continue
                work_id = links.get(file_id)
                if work_id is not None:
                    _update_work_basics(conn, work_id, identity, stamp)
                else:
                    if identity.doi:
                        work_id = db.upsert_work(
                            doi=identity.doi, kind="ARTICLE", title=identity.title,
                            first_author_family=identity.first_author_family,
                            year=identity.year, bib=identity.bib(), conn=conn)
                    else:
                        cursor = conn.execute(
                            "INSERT INTO works (doi, kind, title, first_author_family,"
                            " bib_json, created_at, updated_at) VALUES (NULL, 'ARTICLE',"
                            " ?, ?, ?, ?, ?)",
                            (identity.title, identity.first_author_family,
                             json.dumps(identity.bib(), ensure_ascii=False, sort_keys=True),
                             stamp, stamp))
                        work_id = int(cursor.lastrowid)
                    db.link_work_file(work_id, file_id, library_id, is_primary=True,
                                      status="LINKED", conn=conn)
                    links[file_id] = int(work_id)
                _record_evidence(conn, work_id, identity, stamp)
                _record_mismatch(conn, work_id, identity, stamp)
                if identity.doi:
                    totals.with_doi += 1
                else:
                    totals.without_doi += 1

    executor = ThreadPoolExecutor(max_workers=options.worker_count(),
                                  thread_name_prefix="adopt")
    buffer: list = []
    futures: dict = {}
    index = 0
    cancelled = False
    try:
        while index < len(pending) or futures:
            while index < len(pending) and len(futures) < options.worker_count() * MAX_IO_WINDOW:
                candidate = pending[index]
                index += 1
                futures[executor.submit(_analyze, candidate, cache, str(root))] = candidate
            if cancel.is_set():
                cancelled = True
                break
            if not futures:
                continue
            done, _ = wait(list(futures), timeout=0.25, return_when=FIRST_COMPLETED)
            if not done:
                continue
            for future in done:
                candidate = futures.pop(future)
                try:
                    item = future.result()
                except Exception as exc:  # noqa: BLE001 - isolate one bad file
                    item = {"candidate": candidate,
                            "probe": PdfProbe(path=str(candidate.path),
                                              size_bytes=candidate.size_bytes,
                                              corrupt=True, detail=type(exc).__name__),
                            "identity": None, "error": type(exc).__name__}
                probe = item["probe"]
                if probe.corrupt:
                    totals.corrupt += 1
                    totals.details.setdefault("corrupt", []).append({
                        "rel_path": candidate.rel_path, "detail": probe.detail,
                        "size_bytes": candidate.size_bytes})
                else:
                    if probe.page_count == 1:
                        totals.single_page += 1
                        totals.details.setdefault("single_page", []).append(
                            candidate.rel_path)
                    if probe.is_image_scan:
                        totals.image_scan += 1
                        totals.details.setdefault("image_scan", []).append(
                            candidate.rel_path)
                known_shas[candidate.rel_path] = probe.sha256
                buffer.append(item)
                state["processed"] = state.get("processed", 0) + 1
                state["current_item"] = candidate.rel_path
            if len(buffer) >= BATCH_SIZE:
                if options.dry_run:
                    buffer = []
                else:
                    commit(buffer)
                    buffer = []
                state.update(adopted=totals.adopted, updated=totals.updated,
                             with_doi=totals.with_doi, without_doi=totals.without_doi,
                             corrupt=totals.corrupt, single_page=totals.single_page)
                publish()
        if buffer:
            if not options.dry_run:
                commit(buffer)
            buffer = []
    finally:
        executor.shutdown(wait=not cancelled, cancel_futures=cancelled)

    # Duplicate detection covers skipped rows too: a duplicate matters even when
    # both copies were indexed in an earlier run.
    groups: dict = {}
    for rel, digest in known_shas.items():
        if not digest:
            continue
        groups.setdefault(digest, []).append(rel)
    duplicates = [{"sha256": digest, "count": len(paths),
                   "paths": sorted(paths)[:MAX_REPORT_ITEMS]}
                  for digest, paths in groups.items() if len(paths) > 1]
    duplicates.sort(key=lambda group: (-group["count"], group["sha256"]))
    totals.details["duplicate_sha256_groups"] = duplicates

    report_path = None
    if options.write_report and not options.dry_run:
        try:
            report_path = _write_report(init_portable_root(portable_root), library,
                                        totals, started_at, cancelled)
        except OSError as exc:
            state["error"] = "E_REPORT_WRITE: %s" % exc.__class__.__name__

    state.update(running=False, phase="A", processed=state["processed"],
                 adopted=totals.adopted, updated=totals.updated,
                 skipped=totals.skipped, with_doi=totals.with_doi,
                 without_doi=totals.without_doi, corrupt=totals.corrupt,
                 single_page=totals.single_page, report_path=report_path,
                 cancelled=cancelled, duration_ms=int((time.monotonic() - clock) * 1000))
    publish()

    return {
        "ok": True,
        "library_id": library_id,
        "library": {"id": library["id"], "name": library["name"],
                    "root_path": library["root_path"]},
        "total_pdfs": len(candidates),
        "processed": state["processed"],
        "adopted": totals.adopted,
        "updated": totals.updated,
        "skipped": totals.skipped,
        "with_doi": totals.with_doi,
        "without_doi": totals.without_doi,
        "corrupt": totals.corrupt,
        "single_page": totals.single_page,
        "image_scan": totals.image_scan,
        "duplicate_sha256_groups": len(duplicates),
        "ignored_non_pdf": totals.ignored_non_pdf,
        "ignored_part_files": totals.ignored_part_files,
        "ignored_extensions": ignored_ext,
        "report_path": report_path,
        "cancelled": cancelled,
        "dry_run": bool(options.dry_run),
        "workers": options.worker_count(),
        "duration_ms": state["duration_ms"],
        "files_touched": 0,
    }


# --------------------------------------------------------------------------- #
# Phase A + B entry point
# --------------------------------------------------------------------------- #


def _default_http_client(portable_root):
    """Phase B must honour the portable ``proxy_url``; a missing config is not fatal."""
    try:
        from ..portable import load_config
        from .enrich import UrllibJsonClient

        config = load_config(init_portable_root(portable_root))
        return UrllibJsonClient(proxy_url=getattr(config, "proxy_url", None))
    except Exception:  # noqa: BLE001 - offline scan must still work without B
        return None


def run_adoption(db, portable_root: Path | str, library_id: str, *,
                 workers: int | None = None, limit: int | None = None,
                 dry_run: bool = False, enrich_bib: bool = False,
                 resolve_doi: bool = False, enrich_only: bool = False,
                 write_report: bool = True,
                 cancel_event: threading.Event | None = None,
                 on_progress: Callable[[dict], None] | None = None,
                 http_client=None, polite_delay: float = 0.2) -> dict:
    """Phase A (unless ``enrich_only``) followed by the requested Phase B steps."""
    library = db.get_library(library_id)
    if library is None:
        raise DatabaseError("E_LIBRARY_MISSING", library_id)
    cancel = cancel_event or threading.Event()
    state: dict = {
        "running": True, "library_id": library_id, "phase": "A",
        "total": 0, "processed": 0, "adopted": 0, "updated": 0, "skipped": 0,
        "with_doi": 0, "without_doi": 0, "enriched": 0, "resolved_dois": 0,
        "corrupt": 0, "single_page": 0, "report_path": None, "error": None,
        "cancelled": False, "openalex_quota_exhausted": False, "sources_used": {},
    }

    def emit() -> None:
        if on_progress is None:
            return
        try:
            on_progress(dict(state))
        except Exception:  # noqa: BLE001
            pass

    def phase_a_progress(snapshot: dict) -> None:
        # ``running`` is owned here, not by the walk: ``adopt_library`` closes
        # its own report with ``running=False`` (its part *is* over), and
        # copying that through used to tell the UI the whole adoption had
        # finished before B1/B2 had even started — Wave 13.1.
        state.update({key: value for key, value in snapshot.items()
                      if key not in ("enriched", "resolved_dois", "running")})
        emit()

    def phase_b_progress(prefix: str):
        """Carry the whole B counter through, not just its headline number.

        Wave 12: the UI showed ``0/0`` for the entire enrich and DOI-resolution
        phases because only ``enriched``/``resolved_dois`` were copied out of the
        batch callback. ``total`` and ``processed`` are right there in the same
        dict, so not showing them was a bug, not a limitation.
        """
        def forward(snapshot: dict) -> None:
            state["phase"] = snapshot.get("phase") or prefix
            for key in ("total", "processed", "current_item"):
                if snapshot.get(key) is not None:
                    state[key] = snapshot[key]
            if snapshot.get("openalex_quota_exhausted") is not None:
                state["openalex_quota_exhausted"] = bool(
                    snapshot["openalex_quota_exhausted"])
            if isinstance(snapshot.get("sources_used"), dict):
                state["sources_used"] = dict(snapshot["sources_used"])
            if prefix == "B1":
                state["enriched"] = snapshot.get("enriched", state.get("enriched", 0))
            else:
                state["resolved_dois"] = snapshot.get("resolved",
                                                      state.get("resolved_dois", 0))
            emit()
        return forward

    result: dict = {"ok": True, "library_id": library_id, "enrich_only": bool(enrich_only),
                    "files_touched": 0}
    if not enrich_only:
        scan = adopt_library(
            db, portable_root, library_id,
            AdoptOptions(workers=workers, limit=limit, dry_run=dry_run,
                         write_report=write_report, cancel_event=cancel,
                         on_progress=phase_a_progress))
        result.update(scan)
        state.update({key: scan.get(key) for key in (
            "total_pdfs", "adopted", "updated", "skipped", "with_doi", "without_doi",
            "corrupt", "single_page", "report_path", "cancelled") if key in scan})
        if scan.get("cancelled") or scan.get("error"):
            state.update(running=False, cancelled=bool(scan.get("cancelled")))
            emit()
            return result

    if dry_run:
        state.update(running=False)
        emit()
        return result

    if http_client is None and (enrich_bib or resolve_doi):
        http_client = _default_http_client(portable_root)

    # Wave 19: one breaker for the whole run. A 429 in B1 means the daily
    # allowance is spent, so B2 must not spend a single request rediscovering
    # that fact — and the per-source hit counts stay comparable across phases.
    from .enrich import QuotaState

    quota = QuotaState()

    if enrich_bib:
        state["phase"] = "B1"
        state.update(processed=0, total=0, current_item=None)
        emit()
        from .enrich import enrich_doi_bibliography

        enrichment = enrich_doi_bibliography(
            db, library_id, client=http_client, cancel_event=cancel,
            on_progress=phase_b_progress("B1"),
            polite_delay=polite_delay, quota=quota)
        result["enriched"] = enrichment["enriched"]
        result["bib_not_found"] = enrichment["not_found"]
        result["openalex_quota_exhausted"] = enrichment["openalex_quota_exhausted"]
        state["enriched"] = enrichment["enriched"]
        emit()

    if resolve_doi and not cancel.is_set():
        state["phase"] = "B2"
        state.update(processed=0, total=0, current_item=None)
        emit()
        from .enrich import resolve_missing_dois

        resolution = resolve_missing_dois(
            db, library_id, client=http_client, cancel_event=cancel,
            on_progress=phase_b_progress("B2"),
            polite_delay=polite_delay, quota=quota)
        result["resolved_dois"] = resolution["resolved"]
        result["doi_unverified"] = resolution["unverified"]
        result["doi_not_found"] = resolution["not_found"]
        result["doi_candidates"] = resolution["candidates"][:MAX_REPORT_ITEMS]
        state["resolved_dois"] = resolution["resolved"]

    # Reported even when only one phase ran: the UI badge says "OpenAlex was
    # rate-limited, the free relays finished the job", which is exactly the
    # thing a user should not have to infer from a lower ``enriched`` count.
    result["openalex_quota_exhausted"] = bool(quota.openalex_tripped)
    result["openalex_quota_reason"] = quota.openalex_reason
    result["sources_used"] = quota.sources_used()
    state["openalex_quota_exhausted"] = bool(quota.openalex_tripped)
    state["sources_used"] = quota.sources_used()

    state.update(running=False, phase="done", cancelled=cancel.is_set())
    emit()
    result["cancelled"] = cancel.is_set()
    return result


def _best_parent_library(full_path: Path, others: list) -> dict | None:
    """The most specific registered library whose root contains ``full_path``."""
    best, best_len = None, -1
    for other in others:
        try:
            root = Path(other["root_path"])
        except (KeyError, TypeError):
            continue
        if _same_or_inside(full_path, root):
            length = len(_norm(root))
            if length > best_len:
                best, best_len = other, length
    return best


def remove_library(db, library_id: str, *, reassign_children: bool = False,
                   backup: bool = True, purge_validation_cache: bool = True) -> dict:
    """Deregister a library **without touching a single byte on disk**.

    An empty library is removed outright. Otherwise the caller must opt into
    ``reassign_children``, which first takes an online database backup, then
    re-points every file that lives under an already-registered child library to
    that child (``rel_path`` is recomputed against the child root), and finally
    drops the bookkeeping rows that still referenced the removed registration.

    Wave 20 makes the standalone case first class: a non-empty library with no
    registered child has *nowhere* to re-point its files, so every one of its
    ``files`` rows is dropped, every ``work_files`` link goes with it, and each
    work that is left without a single link is deleted (its
    ``identity_evidence`` rows go too — explicitly, so the cleanup does not
    depend on ``PRAGMA foreign_keys`` being on for this connection). No PDF,
    directory or mtime is read for writing: the whole function only ever issues
    ``DELETE``/``UPDATE`` against ``litman.sqlite3`` and one online backup copy.
    """
    library = db.get_library(library_id)
    if library is None:
        raise DatabaseError("E_LIBRARY_MISSING", library_id)

    file_count = int(db._conn.execute(
        "SELECT COUNT(*) AS n FROM files WHERE library_id = ?", (library_id,)
    ).fetchone()["n"])
    job_count = int(db._conn.execute(
        "SELECT COUNT(*) AS n FROM jobs WHERE library_id = ?", (library_id,)
    ).fetchone()["n"])
    if (file_count or job_count) and not reassign_children:
        raise DatabaseError(
            "E_LIBRARY_NOT_EMPTY",
            "%s still owns %d files and %d jobs; pass --reassign-children to "
            "re-point them before deregistering" % (library_id, file_count, job_count))

    backup_info = None
    if reassign_children and backup and (file_count or job_count):
        backup_info = db.backup_database()

    reassigned = 0
    merged = 0
    dropped = 0
    orphaned_shas: set = set()
    removed_works: list = []
    with db.tx() as conn:
        library_root = Path(library["root_path"])
        others = [dict(row) for row in conn.execute(
            "SELECT id, root_path FROM libraries WHERE id != ?", (library_id,))]
        rows = conn.execute(
            "SELECT id, rel_path, sha256 FROM files WHERE library_id = ? ORDER BY rel_path",
            (library_id,)).fetchall()
        touched_works: set = set()
        for row in rows:
            file_id = int(row["id"])
            full = library_root / str(row["rel_path"])
            target = _best_parent_library(full, others)
            links = conn.execute(
                "SELECT work_id FROM work_files WHERE file_id = ?", (file_id,)).fetchall()
            touched_works.update(int(link["work_id"]) for link in links)
            if target is None:
                conn.execute("DELETE FROM work_files WHERE file_id = ?", (file_id,))
                conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
                if row["sha256"]:
                    orphaned_shas.add(str(row["sha256"]))
                dropped += 1
                continue
            new_rel = _rel_posix(full, Path(target["root_path"]))
            existing = conn.execute(
                "SELECT id FROM files WHERE library_id = ? AND rel_path = ?",
                (target["id"], new_rel)).fetchone()
            if existing is not None:
                # The child already indexed this exact file: repoint the links and
                # drop the duplicate row instead of tripping UNIQUE(library, rel).
                for link in links:
                    conn.execute(
                        "INSERT OR IGNORE INTO work_files (work_id, file_id, library_id,"
                        " is_primary, status) VALUES (?, ?, ?, 0, 'LINKED')",
                        (link["work_id"], existing["id"], target["id"]))
                conn.execute("DELETE FROM work_files WHERE file_id = ?", (file_id,))
                conn.execute("DELETE FROM files WHERE id = ?", (file_id,))
                if row["sha256"]:
                    orphaned_shas.add(str(row["sha256"]))
                merged += 1
                continue
            conn.execute("UPDATE files SET library_id = ?, rel_path = ? WHERE id = ?",
                         (target["id"], new_rel, file_id))
            conn.execute("UPDATE work_files SET library_id = ? WHERE file_id = ?",
                         (target["id"], file_id))
            reassigned += 1

        conn.execute("DELETE FROM work_files WHERE library_id = ?", (library_id,))
        conn.execute("DELETE FROM files WHERE library_id = ?", (library_id,))
        conn.execute("DELETE FROM jobs WHERE library_id = ?", (library_id,))
        conn.execute("DELETE FROM file_operations WHERE library_id = ?", (library_id,))
        conn.execute("DELETE FROM approvals WHERE library_id = ?", (library_id,))
        conn.execute("DELETE FROM legacy_imports WHERE library_id = ?", (library_id,))
        orphans = 0
        for work_id in sorted(touched_works):
            remaining = conn.execute(
                "SELECT COUNT(*) AS n FROM work_files WHERE work_id = ?", (work_id,)
            ).fetchone()["n"]
            if not remaining:
                conn.execute("DELETE FROM works WHERE id = ?", (work_id,))
                removed_works.append(int(work_id))
                orphans += 1
        # ``identity_evidence.work_id`` is declared ON DELETE CASCADE, but the
        # cascade is only as reliable as this connection's ``PRAGMA foreign_keys``
        # — and an orphaned evidence row is a permanent lie about a work that no
        # longer exists. Deleting them by id is two extra statements, so: do it.
        for work_id in removed_works:
            conn.execute("DELETE FROM identity_evidence WHERE work_id = ?", (work_id,))
        # The probe cache is keyed by sha256 and shared by every library. A row is
        # only garbage once *no* surviving file still carries that digest, which
        # is exactly what the NOT EXISTS guard asks — so a duplicate that was
        # merged into a child keeps its cache entry.
        if purge_validation_cache and orphaned_shas:
            for sha in sorted(orphaned_shas):
                conn.execute(
                    "DELETE FROM validation_cache WHERE sha256 = ?"
                    " AND NOT EXISTS (SELECT 1 FROM files WHERE sha256 = ?)",
                    (sha, sha))
        conn.execute("DELETE FROM libraries WHERE id = ?", (library_id,))

    return {"ok": True, "removed": library_id, "files_reassigned": reassigned,
            "files_merged": merged, "files_dropped": dropped,
            "files_removed": dropped + merged,
            "works_removed": orphans, "backup": backup_info, "files_touched": 0}


__all__ = ["AdoptOptions", "adopt_library", "remove_library", "run_adoption", "PROBE_VERSION"]