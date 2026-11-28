"""Archive commit path: the only writer of SUCCESS, plus copy/replace/dedup/recovery.

Boundaries kept here:
    * SUCCESS is written last, and only after the bytes are on disk and recorded;
    * a failure before that leaves the item at VERIFIED so a retry resumes;
    * replacing a corrupted PDF keeps no long-term backup (R3-14A) — and says so;
    * dedup never crosses a library boundary (R5-26B / A-14).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import uuid
from pathlib import Path

from ..validation import WorkTarget, validate_candidate
from ..validation.pdf_tech import sha256_of
from . import naming as naming_mod
from . import planner as planner_mod


class ArchiveError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


def _rel(path: Path, root: Path) -> str:
    return str(Path(path).resolve().relative_to(root.resolve())).replace(os.sep, "/")


def _stage(root: Path, payload: Path) -> Path:
    staging = root / ".staging"
    staging.mkdir(parents=True, exist_ok=True)
    target = staging / (uuid.uuid4().hex + ".pdf")
    shutil.copyfile(payload, target)
    return target


def _require_verified(outcome) -> None:
    if not getattr(outcome, "passed", False) or getattr(outcome, "decision", None) != "VERIFIED":
        raise ArchiveError("E_NOT_VERIFIED",
                           "candidate did not pass dual validation (%s)"
                           % getattr(outcome, "decision", "UNKNOWN"))


def archive_verified(db, candidate_pdf, outcome, target: WorkTarget, library_id: str, *,
                     job_item_id: int | None = None, template: str | None = None,
                     bib: dict | None = None) -> dict:
    """Copy -> stage -> PREPARED -> os.replace -> single-tx DB writes -> SUCCESS.

    ``bib`` is the structured provenance payload from the discovery stage
    (ADR-0002); it is merged into ``works.bib_json`` so the identity of the
    metadata source survives archiving. It never overrides a non-empty ``isbn``.
    """
    _require_verified(outcome)
    library = db.get_library(library_id)
    if library is None:
        raise ArchiveError("E_LIBRARY_MISSING", library_id)
    root = Path(library["root_path"])
    if not root.is_dir():
        raise ArchiveError("E_LIBRARY_ROOT", str(root))

    existing = db.get_work_by_doi(target.doi) if target.doi else None
    try:
        naming = naming_mod.build_name(target, template=template)
        destination = naming_mod.resolve_target_path(root, naming, doi=target.doi,
                                                     same_work=existing is not None)
    except naming_mod.NamingError as exc:
        # A-15: naming failure must never advance the item to SUCCESS.
        raise ArchiveError(exc.code, exc.detail) from exc

    staged = _stage(root, Path(candidate_pdf))
    staged_sha = sha256_of(staged)
    op_id = db.prepare_file_operation("MOVE", library_id, str(destination),
                                      source_sha256=staged_sha)
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        os.replace(staged, destination)
    except OSError as exc:
        staged.unlink(missing_ok=True)
        db.commit_file_operation(op_id, status="NEEDS_RECONCILIATION")
        raise ArchiveError("E_ARCHIVE_MOVE", str(exc)) from exc

    rel_path = _rel(destination, root)
    size = destination.stat().st_size
    mtime_ns = destination.stat().st_mtime_ns

    with db.tx() as conn:
        work_id = db.upsert_work(doi=target.doi, kind=target.kind, title=target.title,
                                 first_author_family=target.first_author_family,
                                 isbn=target.isbn, edition=target.edition, year=target.year,
                                 bib=bib, conn=conn)
        file_id = db.upsert_file(library_id=library_id, rel_path=rel_path, size_bytes=size,
                                 sha256=staged_sha, mtime_ns=mtime_ns,
                                 tech_state=outcome.tech.status,
                                 validator_version=outcome.tech.validator_version, conn=conn)
        db.link_work_file(work_id, file_id, library_id,
                          is_primary=existing is None, conn=conn)

    db.commit_file_operation(op_id, status="COMMITTED")
    if job_item_id is not None:
        db.update_item_stage(job_item_id, "SUCCESS", state="SUCCESS", verified=True)

    return {"work_id": work_id, "file_id": file_id, "rel_path": rel_path,
            "sha256": staged_sha, "library_id": library_id,
            "old_backup_kept": False, "op_id": op_id}


def copy_verified_across_libraries(db, doi: str, source_library_id: str, target_library_id: str,
                                   work_target: WorkTarget, *, template: str | None = None,
                                   job_item_id: int | None = None,
                                   validator_backend=None) -> dict:
    """Copy a verified PDF into another library; the source file is never touched."""
    source_library = db.get_library(source_library_id)
    target_library = db.get_library(target_library_id)
    if source_library is None or target_library is None:
        raise ArchiveError("E_LIBRARY_MISSING", "%s -> %s" % (source_library_id, target_library_id))
    if source_library_id == target_library_id:
        raise ArchiveError("E_SAME_LIBRARY", "cross-library copy needs two libraries")

    work = db.get_work_by_doi(doi)
    if work is None:
        raise ArchiveError("E_WORK_MISSING", doi or "")
    links = db.list_work_files(work_id=work["id"], library_id=source_library_id)
    if not links:
        raise ArchiveError("E_SOURCE_FILE_MISSING", "no verified file in %s" % source_library_id)
    source_path = Path(source_library["root_path"]) / links[0]["rel_path"]
    if not source_path.is_file():
        raise ArchiveError("E_SOURCE_FILE_MISSING", str(source_path))

    staging_root = Path(target_library["root_path"])
    staged = _stage(staging_root, source_path)
    try:
        outcome = validate_candidate(staged, work_target, backend=validator_backend)
        _require_verified(outcome)
        result = archive_verified(db, staged, outcome, work_target, target_library_id,
                                  job_item_id=job_item_id, template=template)
    finally:
        staged.unlink(missing_ok=True)

    result["source_untouched"] = str(source_path)
    return result


def replace_corrupted_pdf(db, candidate_pdf, target_work: WorkTarget, library_id: str,
                          old_rel_path: str, *, plan: dict, approval_id: str,
                          job_item_id: int | None = None, validator_backend=None) -> dict:
    """A-09/A-10: verify, approve, re-hash the old file, then replace atomically."""
    library = db.get_library(library_id)
    if library is None:
        raise ArchiveError("E_LIBRARY_MISSING", library_id)
    root = Path(library["root_path"])
    old_path = root / old_rel_path
    if not old_path.is_file():
        raise ArchiveError("E_TARGET_MISSING", str(old_path))

    outcome = validate_candidate(candidate_pdf, target_work, backend=validator_backend)
    _require_verified(outcome)

    if planner_mod.compute_plan_sha256(plan) != plan.get("plan_sha256"):
        raise ArchiveError("E_PLAN_TAMPERED", "plan digest mismatch")
    db.verify_and_consume_approval(approval_id, plan["plan_sha256"], library_id)

    expected_old = None
    for action in plan.get("actions", []):
        if str(Path(action.get("target_path") or "")) == str(old_path):
            expected_old = action.get("expected_target_sha256")
            break
    if expected_old is None:
        raise ArchiveError("E_PLAN_TARGET", "plan has no action for %s" % old_rel_path)
    if sha256_of(old_path) != expected_old:
        raise ArchiveError("E_TARGET_DRIFT", "old file changed since the plan was approved")

    staged = _stage(root, Path(candidate_pdf))
    staged_sha = sha256_of(staged)
    op_id = db.prepare_file_operation("REPLACE", library_id, str(old_path),
                                      source_sha256=staged_sha,
                                      expected_sha256=expected_old)
    try:
        os.replace(staged, old_path)  # no long-term backup of the corrupted file (R3-14A)
    except OSError as exc:
        staged.unlink(missing_ok=True)
        db.commit_file_operation(op_id, status="NEEDS_RECONCILIATION")
        raise ArchiveError("E_REPLACE_FAILED", str(exc)) from exc

    size = old_path.stat().st_size
    with db.tx() as conn:
        work_id = db.upsert_work(doi=target_work.doi, kind=target_work.kind,
                                 title=target_work.title,
                                 first_author_family=target_work.first_author_family,
                                 isbn=target_work.isbn, edition=target_work.edition,
                                 year=target_work.year, conn=conn)
        file_id = db.upsert_file(library_id=library_id, rel_path=old_rel_path, size_bytes=size,
                                 sha256=staged_sha, mtime_ns=old_path.stat().st_mtime_ns,
                                 tech_state=outcome.tech.status,
                                 validator_version=outcome.tech.validator_version, conn=conn)
        db.link_work_file(work_id, file_id, library_id, is_primary=True, conn=conn)

    db.commit_file_operation(op_id, status="COMMITTED")
    if job_item_id is not None:
        db.update_item_stage(job_item_id, "SUCCESS", state="SUCCESS", verified=True)

    return {"replaced": str(old_path), "sha256": staged_sha, "old_backup_kept": False,
            "work_id": work_id, "file_id": file_id}


def plan_dedup(db, library_id: str) -> dict:
    """Same library, same work, identical bytes, never the last/primary copy."""
    rows = db.list_work_files(library_id=library_id)
    by_work = {}
    for row in rows:
        by_work.setdefault(row["work_id"], []).append(row)

    actions = []
    review = []
    for work_id, links in sorted(by_work.items()):
        by_sha = {}
        for link in links:
            by_sha.setdefault(link["sha256"], []).append(link)
        for sha, group in by_sha.items():
            if len(group) < 2:
                continue
            primary = next((item for item in group if item["is_primary"]), None)
            keep = primary or group[0]
            if primary is None and len(group) == 1:
                continue
            for extra in group:
                if extra["id"] == keep["id"]:
                    continue
                root = Path(db.get_library(library_id)["root_path"])
                path = root / extra["rel_path"]
                if not path.is_file():
                    continue
                actions.append({
                    "op_type": "DELETE",
                    "source_path": str(path),
                    "target_path": None,
                    "expected_source_sha256": sha,
                    "expected_target_sha256": None,
                    "work_doi": extra.get("doi"),
                })
        if len(by_sha) > 1:
            review.append({"work_id": work_id, "reason": "CONFLICT_DIFFERENT_BYTES",
                           "sha256": sorted(by_sha)})

    plan = planner_mod.build_plan(db, library_id, "dedup", actions, recursive=False)
    plan["review_required"] = review
    plan["plan_sha256"] = planner_mod.compute_plan_sha256(plan)
    return plan


def apply_plan(db, plan: dict, approval_id: str) -> dict:
    return planner_mod.apply_plan(db, plan, approval_id)


def import_manual_pdf(db, pdf_path, target_work: WorkTarget, library_id: str, *,
                      replace_plan: dict | None = None, approval_id: str | None = None,
                      job_item_id: int | None = None, validator_backend=None,
                      template: str | None = None) -> dict:
    outcome = validate_candidate(pdf_path, target_work, backend=validator_backend)
    if not outcome.passed:
        raise ArchiveError("E_NOT_VERIFIED",
                           "manual PDF failed validation: %s (%s)"
                           % (outcome.decision, outcome.identity.method))
    if replace_plan is not None:
        if not approval_id:
            raise ArchiveError("E_APPROVAL_REQUIRED", "replacement needs an approval")
        rel = replace_plan.get("target_rel_path") or replace_plan["actions"][0]["target_path"]
        library = db.get_library(library_id)
        rel_path = rel
        try:
            rel_path = str(Path(rel).resolve().relative_to(Path(library["root_path"]).resolve()))
            rel_path = rel_path.replace(os.sep, "/")
        except ValueError:
            rel_path = str(rel)
        return replace_corrupted_pdf(db, pdf_path, target_work, library_id, rel_path,
                                     plan=replace_plan, approval_id=approval_id,
                                     job_item_id=job_item_id, validator_backend=validator_backend)
    return archive_verified(db, pdf_path, outcome, target_work, library_id,
                            job_item_id=job_item_id, template=template)


def reconcile_incomplete_operations(db) -> dict:
    """Trust the disk, not the intent: confirm or escalate, never overwrite twice."""
    report = {"committed": [], "needs_reconciliation": []}
    for op in db.find_incomplete_operations():
        target = Path(op["target_path"])
        expected = op.get("expected_sha256") or op.get("source_sha256")
        if target.is_file() and expected and sha256_of(target) == expected:
            db.commit_file_operation(op["op_id"], status="COMMITTED")
            report["committed"].append(op["op_id"])
        else:
            db.commit_file_operation(op["op_id"], status="NEEDS_RECONCILIATION")
            report["needs_reconciliation"].append({"op_id": op["op_id"],
                                                   "path": str(target),
                                                   "reason": "disk does not match intent"})
    return report
