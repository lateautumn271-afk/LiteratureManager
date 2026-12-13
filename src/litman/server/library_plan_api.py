"""Two-phase plans (ADR-0003): produce a read-only plan, then approve and apply.

Split out of ``library_api`` in Wave 13. ``/plan`` produces a plan file and
nothing else; ``/apply`` refuses to run without a non-empty human summary,
records a one-shot approval and only then calls
:func:`litman.archive.apply_plan`. There is no ``--yes`` path anywhere, and the
``/plan/start`` + ``/apply/start`` twins reuse the exact same bodies so the
streamed and the blocking path can never diverge.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Callable

from aiohttp import web

from ..archive import PlanError, apply_plan, plan_dedup, plan_organize
from ..archive import planner as planner_mod
from ..migration import cross_library as migration
from ..db import DatabaseError
from ..portable import init_portable_root
from . import db_access
from .library_shared import (
    OPENER,
    ROOT,
    _db_failure,
    _db_status,
    _json,
    _library_exists,
    _read_json,
)
from .task_runner import TASKS, TaskCancelled

PLAN_KINDS = ("dedup", "organize")
#: A plan file is named by the first 16 hex chars of its own digest. The client
#: may send the stem or the full 64-char sha; both are accepted, nothing else is.
PLAN_FILE_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")


def _plan_error_status(code: str) -> int:
    if code in ("E_APPROVAL_REQUIRED", "E_APPROVAL_MISSING", "E_APPROVAL_PLAN_MISMATCH",
                "E_APPROVAL_LIBRARY_MISMATCH", "E_APPROVAL_CONSUMED", "E_APPROVAL_EXPIRED",
                "E_APPROVAL_UNKNOWN", "E_PLAN_TAMPERED", "E_PLAN_MISSING"):
        return 400
    if code in ("E_TARGET_DRIFT", "E_OP_FAILED", "E_TARGET_EXISTS"):
        return 409
    return 400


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


# 错误码 → HTTP 状态。迁移是"可能动用户文件"的动作，语义要精确：找不到目标库是
# 404，审批/入参/计划本身的问题一律 400。
_MIGRATE_NOT_FOUND = frozenset({"E_LIBRARY_MISSING", "E_PLAN_MISSING"})


def _migrate_failure(exc) -> web.Response:
    status = 404 if exc.code in _MIGRATE_NOT_FOUND else 400
    body = {"ok": False, "error": exc.code, "detail": exc.detail}
    body.update(exc.extra)
    return _json(body, status)


async def _migrate_plan(request: web.Request) -> web.Response:
    """``POST /api/library/migrate/plan``：只读算计划，一个文件都不动。"""
    root_key: Path = request.app[ROOT]
    payload = await _read_json(request)
    target = str(payload.get("target_library_id") or "").strip()
    work_keys = payload.get("work_keys")
    job_id = payload.get("job_id")
    if work_keys is not None and not isinstance(work_keys, list):
        return _json({"ok": False, "error": "E_WORK_KEYS_SHAPE",
                      "detail": "work_keys must be a list"}, 400)
    paths = init_portable_root(root_key)

    def _run() -> dict:
        with db_access.short_db(root_key) as database:
            return migration.plan_migration(
                database, paths, target_library_id=target,
                work_keys=work_keys, job_id=job_id)

    try:
        plan = await asyncio.to_thread(_run)
    except migration.CrossLibraryError as exc:
        return _migrate_failure(exc)
    except DatabaseError as exc:
        return _db_failure(exc)
    return _json(dict(plan, ok=True))


async def _migrate_execute(request: web.Request) -> web.Response:
    """``POST /api/library/migrate/execute``：ADR-0003 审批门之后的真实搬移。"""
    root_key: Path = request.app[ROOT]
    payload = await _read_json(request)
    # 审批门放在最前面：没有明确 true 就一个字节都不动，也不去读计划文件。
    if payload.get("approved") is not True:
        return _json({"ok": False, "error": "E_APPROVAL_REQUIRED",
                      "detail": "迁移文件必须显式审批：请传 approved=true"}, 400)
    plan_id = str(payload.get("plan_id") or "").strip()
    if not plan_id:
        return _json({"ok": False, "error": "E_PLAN_MISSING",
                      "detail": "plan_id is required"}, 400)
    plan_sha = payload.get("plan_sha256")
    paths = init_portable_root(root_key)

    def _run() -> dict:
        with db_access.short_db(root_key) as database:
            return migration.execute_migration(
                database, paths, plan_id=plan_id, approved=True,
                plan_sha256=str(plan_sha) if plan_sha else None)

    try:
        result = await asyncio.to_thread(_run)
    except migration.CrossLibraryError as exc:
        return _migrate_failure(exc)
    except DatabaseError as exc:
        return _db_failure(exc)
    return _json(result)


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


def add_routes(app: web.Application) -> None:
    """Mount the planning surface; called once by :func:`library_api.add_routes`."""
    router = app.router
    # Declared before the ``{lib_id}`` routes so the literal segment always wins.
    router.add_post("/api/libraries/plans/open", _plan_open)
    router.add_post("/api/libraries/{lib_id}/plan", _plan)
    # Declared after the literal ``/plan`` route: aiohttp matches in order, and
    # ``/plan/start`` is a longer path so the two can never shadow each other.
    router.add_post("/api/libraries/{lib_id}/plan/start", _plan_start)
    router.add_post("/api/libraries/{lib_id}/apply", _apply)
    router.add_post("/api/libraries/{lib_id}/apply/start", _apply_start)
    # Wave 42A：跨库迁移。用 /api/library/（单数）与既有的 /api/libraries/{id} 区分开，
    # 它不是"某一库内部"的操作，而是"把文献从 A 库搬到 B 库"。
    router.add_post("/api/library/migrate/plan", _migrate_plan)
    router.add_post("/api/library/migrate/execute", _migrate_execute)
