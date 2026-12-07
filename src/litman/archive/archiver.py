"""Archive commit path: the only writer of SUCCESS, plus copy/replace/dedup/recovery.

Boundaries kept here:
    * SUCCESS is written last, and only after the bytes are on disk and recorded;
    * a failure before that leaves the item at VERIFIED so a retry resumes;
    * replacing a corrupted PDF keeps no long-term backup (R3-14A) — and says so;
    * dedup never crosses a library boundary (R5-26B / A-14).
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import uuid
from dataclasses import replace
from pathlib import Path

from ..discovery.bib_record import extract_first_author_family
from ..validation import WorkTarget, validate_candidate
from ..validation.identity import arxiv_sidebar_match, classify_identity, extract_dois
from ..validation.pdf_tech import sha256_of, validate_pdf_technical
from . import naming as naming_mod
from . import planner as planner_mod

#: ``--move-processed`` 的去处。刻意做成暂存目录下的子目录，且扫描只取**顶层**
#: ``*.pdf``，所以搬进来的文件不会被下一轮当成待导入文件重新捞一遍。
PROCESSED_DIRNAME = "_imported"

KINDS = ("ARTICLE", "BOOK", "CHAPTER")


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

    # A work row alone does not mean this library already holds the bytes: the
    # discovery stage now persists work metadata (V2.10) before anything is
    # downloaded, so "same work" must be decided by the presence of a file link.
    existing = db.get_work_by_doi(target.doi) if target.doi else None
    existing_links = (db.list_work_files(work_id=existing["id"], library_id=library_id)
                      if existing else [])
    has_existing_file = bool(existing_links)
    try:
        naming = naming_mod.build_name(target, template=template)
        destination = naming_mod.resolve_target_path(root, naming, doi=target.doi,
                                                     same_work=has_existing_file)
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
                          is_primary=not has_existing_file, conn=conn)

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


def plan_dedup(db, library_id: str, *, on_progress=None, cancel_event=None) -> dict:
    """Same library, same work, identical bytes, never the last/primary copy."""
    rows = db.list_work_files(library_id=library_id)
    by_work = {}
    for row in rows:
        by_work.setdefault(row["work_id"], []).append(row)

    def report(done: int, total: int, current=None) -> None:
        if on_progress is None:
            return
        try:
            on_progress({"phase": "dedup", "done": done, "total": total,
                         "current_item": current})
        except Exception:  # noqa: BLE001 - a UI callback must never break a plan
            pass

    actions = []
    review = []
    groups = sorted(by_work.items())
    report(0, len(groups))
    for index, (work_id, links) in enumerate(groups, 1):
        if cancel_event is not None and cancel_event.is_set():
            raise planner_mod.PlanError("E_PLAN_CANCELLED",
                                        "cancelled after %d of %d" % (index - 1, len(groups)))
        report(index, len(groups), str(work_id))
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


def apply_plan(db, plan: dict, approval_id: str, **kwargs) -> dict:
    """Forward to the planner; ``on_progress``/``cancel_event`` ride along."""
    return planner_mod.apply_plan(db, plan, approval_id, **kwargs)


def import_manual_pdf(db, pdf_path, target_work: WorkTarget, library_id: str, *,
                      replace_plan: dict | None = None, approval_id: str | None = None,
                      job_item_id: int | None = None, validator_backend=None,
                      template: str | None = None,
                      reject_single_page: bool = False) -> dict:
    outcome = validate_candidate(pdf_path, target_work, backend=validator_backend)
    if reject_single_page and outcome.tech.page_count == 1:
        # 出版商"试读一页"落地页与真实论文在书目校验上往往无法区分（首页标题、
        # 作者、DOI 全都在），只能靠页数这条硬指标把它们挡在库外。
        raise ArchiveError("E_SINGLE_PAGE_PREVIEW",
                           "single-page PDF looks like a preview page (%s)" % target_work.doi)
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


# --------------------------------------------------------------- V2.10 入口桥
#
# `manual-import --dir` 的语义边界：这里**只**做「把暂存目录里已经存在的 PDF
# 认领到已知书目身份上」。它不发起任何网络请求、不猜 DOI、不生成新元数据；
# 认领成功后仍走 `validate_candidate` 双门 + `archive_verified` 唯一终态写手，
# 因此批量入口与单文件入口、与下载链的落库路径完全一致，不存在第二条 SUCCESS
# 通道。


class _Candidate:
    """一条可归档目标：书目身份 + 它来自哪条 ``job_item``（没有则为 ``None``）。"""

    __slots__ = ("target", "job_item_id")

    def __init__(self, target: WorkTarget, job_item_id=None) -> None:
        self.target = target
        self.job_item_id = job_item_id


def _year_of(item) -> int | None:
    """``bib_json`` 里的年份是 ``_merge_bib`` 落进去的，行本身没有 year 列。"""
    raw = item.get("year")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    blob = item.get("bib_json")
    if not blob:
        return None
    try:
        parsed = json.loads(blob)
    except (TypeError, ValueError):
        return None
    year = parsed.get("year") if isinstance(parsed, dict) else None
    if isinstance(year, int) and not isinstance(year, bool):
        return year
    return None


def _target_from_item(item):
    doi = str(item.get("doi") or "").strip()
    if not doi:
        return None
    kind = item.get("kind")
    return WorkTarget(
        doi=doi,
        title=(str(item.get("title") or "").strip() or None),
        first_author_family=(str(item.get("first_author_family") or "").strip() or None),
        year=_year_of(item),
        kind=kind if kind in KINDS else "ARTICLE",
        isbn=(str(item.get("isbn") or "").strip() or None),
        edition=(str(item.get("edition") or "").strip() or None),
    )


def _candidates_from_manifest(manifest_path) -> list:
    from ..reporting import MANIFEST_SCHEMA

    payload = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    schema = payload.get("schema")
    if schema != MANIFEST_SCHEMA:
        raise ArchiveError("E_MANIFEST_SCHEMA", "expected %s, got %r" % (MANIFEST_SCHEMA, schema))
    out = []
    for item in payload.get("items") or []:
        target = _target_from_item(item)
        if target is not None:
            out.append(_Candidate(target, item.get("job_item_id")))
    return out


def _candidates_from_db(db, job_id=None) -> list:
    if job_id is not None:
        rows = db.list_unresolved_job_items(job_id=job_id)
    else:
        # 没给 --job 也没给 --manifest 时退化成"整库已知著作"，靠书目证据认领。
        rows = [dict(row) for row in db._conn.execute(
            "SELECT NULL AS job_item_id, doi, title, first_author_family, kind, isbn,"
            " edition, bib_json FROM works WHERE doi IS NOT NULL ORDER BY doi").fetchall()]
    out = []
    for row in rows:
        target = _target_from_item(row)
        if target is not None:
            out.append(_Candidate(target, row.get("job_item_id")))
    return out


def _pdf_corpus(tech) -> str:
    parts = [str(value) for value in (tech.metadata or {}).values() if value]
    parts.append(tech.text_sample or "")
    return "\n".join(parts)


def _match_by_doi(corpus: str, by_doi: dict) -> list:
    hits = {}
    for doi in extract_dois(corpus):
        candidate = by_doi.get(doi.strip().lower())
        if candidate is not None:
            hits[candidate.target.doi.lower()] = candidate
    return list(hits.values())


def _match_by_arxiv(corpus: str, candidates) -> list:
    return [item for item in candidates if arxiv_sidebar_match(corpus, item.target.doi)]


def _match_by_composite(tech, candidates) -> list:
    out = []
    for item in candidates:
        result = classify_identity(tech.metadata, tech.text_sample, item.target,
                                   page_count=tech.page_count,
                                   has_text_layer=tech.has_text_layer)
        if result.method == "MATCHED_BY_COMPOSITE_EVIDENCE":
            out.append(item)
    return out


def _match_candidate(path: Path, tech, candidates, by_doi: dict, by_filename: dict):
    """三级匹配：文件名 → PDF 内嵌 DOI/arXiv 侧栏 → 复合书目证据唯一命中。

    返回 ``(candidate, matched_by, detail)``；未命中/有歧义时候选为 ``None``。
    """
    by_name = by_filename.get(path.name.strip().lower())
    if by_name is not None:
        return by_name, "filename", ""

    corpus = _pdf_corpus(tech)
    pool = _match_by_doi(corpus, by_doi)
    matched_by = "pdf_doi"
    if not pool:
        pool = _match_by_arxiv(corpus, candidates)
        matched_by = "arxiv_sidebar"
    if not pool:
        pool = _match_by_composite(tech, candidates)
        matched_by = "composite_evidence"
    if not pool:
        return None, "", ""
    if len(pool) == 1:
        return pool[0], matched_by, ""

    # 多命中：先用复合证据收窄。正文里顺带引用了另一篇候选文献的 DOI 是常见的
    # 假阳性来源，标题/作者/年份三件套能把它筛掉。
    narrowed = _match_by_composite(tech, pool)
    if len(narrowed) == 1:
        return narrowed[0], matched_by + "+composite", ""
    return None, "", "AMBIGUOUS: " + ", ".join(sorted(item.target.doi for item in pool))


def _existing_archived(db, target: WorkTarget, library_id: str, root: Path):
    work = db.get_work_by_doi(target.doi) if target.doi else None
    if work is None:
        return []
    links = db.list_work_files(work_id=work["id"], library_id=library_id)
    return [link for link in links if (root / link["rel_path"]).is_file()]


def _backfill_target(target, db, tech_metadata) -> tuple:
    """归档前只补空位：先 DB，再 PDF 内嵌属性（ADR-0002：查不到就空着）。

    ``archive_verified`` 要求标题与第一作者，裸 DOI 的 Stage-3 归档就卡在
    ``E_AUTHOR_MISSING``；但补全绝不等于编造——两个来源都没有就照旧报错。
    """
    patch: dict = {}
    filled: list = []
    title = str(getattr(target, "title", "") or "").strip()
    family = str(getattr(target, "first_author_family", "") or "").strip()
    year = getattr(target, "year", None)

    doi = str(getattr(target, "doi", "") or "").strip()
    if doi:
        try:
            work = db.get_work_by_doi(doi)
        except Exception:  # noqa: BLE001 - 补全失败不阻断归档判定
            work = None
        if isinstance(work, dict):
            if not title and str(work.get("title") or "").strip():
                patch["title"] = str(work["title"]).strip()
            if not family and str(work.get("first_author_family") or "").strip():
                patch["first_author_family"] = str(work["first_author_family"]).strip()
            if year in (None, "") and work.get("year") not in (None, ""):
                try:
                    patch["year"] = int(work["year"])
                except (TypeError, ValueError):
                    pass

    metadata = tech_metadata if isinstance(tech_metadata, dict) else {}
    if not patch.get("title", title) and str(metadata.get("title") or "").strip():
        patch["title"] = str(metadata["title"]).strip()
    if not patch.get("first_author_family", family):
        derived = extract_first_author_family(
            metadata.get("author") or metadata.get("authors") or metadata.get("creator"))
        if derived:
            patch["first_author_family"] = derived
    if not patch:
        return target, filled
    # ``WorkTarget`` 是 frozen dataclass：setattr 会抛 FrozenInstanceError，
    # 必须走 dataclasses.replace 造一个新值（旧的 copy+setattr 在真实对象上
    # 永远静默失败，于是"补全"从来没生效过）。
    enriched = target
    try:
        enriched = replace(target, **patch)
    except (TypeError, ValueError):
        try:
            enriched = copy.copy(target)
            for key, value in patch.items():
                setattr(enriched, key, value)
        except Exception:  # noqa: BLE001 - 不可复制的替身保持原样
            return target, []
    filled = list(patch)
    return enriched, filled


def _import_one(db, path: Path, library_id: str, root: Path, candidates, by_doi: dict,
                by_filename: dict, *, allow_single_page: bool, validator_backend,
                template) -> dict:
    entry = {"file": path.name, "status": "", "doi": None, "matched_by": "",
             "detail": "", "error_code": None, "rel_path": None, "job_item_id": None}

    tech = validate_pdf_technical(path, backend=validator_backend)
    candidate, matched_by, detail = _match_candidate(path, tech, candidates, by_doi,
                                                     by_filename)
    if candidate is None:
        entry["status"] = "AMBIGUOUS" if detail else "UNMATCHED"
        entry["detail"] = detail or "没有候选书目能吃下这个文件"
        entry["error_code"] = "E_AMBIGUOUS_MATCH" if detail else "E_NO_CANDIDATE"
        return entry

    target = candidate.target
    # 裸 DOI 记录常常只有编号：先用库里的较新书目补，再用 PDF 内嵌属性补空位，
    # 否则 archive_verified 只能以 E_AUTHOR_MISSING 拒收（用户看到的就是"没反应"）。
    target, _filled = _backfill_target(target, db, getattr(tech, "metadata", None))
    entry["doi"] = target.doi
    entry["matched_by"] = matched_by
    entry["job_item_id"] = candidate.job_item_id
    if _filled:
        entry["filled"] = list(_filled)

    # 唯一判定真源：命中候选后仍完整走一遍双门，绝不因为匹配阶段已经看过 PDF
    # 就跳过校验。job_item_id 刻意不传——校验副作用改状态属于下载链的语义，
    # 批量导入只在自己的结果里记账。
    outcome = validate_candidate(path, target, backend=validator_backend)
    if not outcome.passed:
        entry["status"] = "INVALID_PDF" if outcome.decision == "INVALID_PDF" else "NEED_REVIEW"
        entry["detail"] = "%s (%s)" % (outcome.decision, outcome.identity.method)
        entry["error_code"] = ("E_INVALID_PDF" if outcome.decision == "INVALID_PDF"
                               else "E_NEED_REVIEW")
        return entry

    if outcome.tech.page_count == 1 and not allow_single_page:
        entry["status"] = "SINGLE_PAGE_PREVIEW"
        entry["detail"] = "单页 PDF 疑似出版商预览页；确属一页文献请加 --allow-single-page"
        entry["error_code"] = "E_SINGLE_PAGE_PREVIEW"
        return entry

    # ADR-0003：库里已经有文件时绝不静默覆盖。完好的算重复导入，损坏的必须
    # 走人工审批（replace_corrupted_pdf），两条路都不写第二次 SUCCESS。
    present = _existing_archived(db, target, library_id, root)
    if present:
        primary = next((link for link in present if link.get("is_primary")), present[0])
        old_path = root / primary["rel_path"]
        old_tech = validate_pdf_technical(old_path, backend=validator_backend)
        entry["rel_path"] = primary["rel_path"]
        if old_tech.status == "OK":
            entry["status"] = "ALREADY_ARCHIVED"
            entry["detail"] = "库里已有完好文件，未覆盖"
            if candidate.job_item_id is not None:
                db.update_item_stage(candidate.job_item_id, "SUCCESS_EXISTING",
                                     state="SUCCESS", verified=True)
            return entry
        entry["status"] = "NEED_APPROVAL"
        entry["detail"] = "已有文件损坏（%s），按 ADR-0003 必须人工审批后才可替换" % old_tech.status
        entry["error_code"] = "E_EXISTING_DAMAGED"
        return entry

    try:
        result = archive_verified(db, path, outcome, target, library_id,
                                  job_item_id=candidate.job_item_id, template=template)
    except ArchiveError as exc:
        entry["status"] = "ERROR"
        entry["detail"] = exc.detail or exc.code
        entry["error_code"] = exc.code
        return entry

    entry["status"] = "SUCCESS"
    entry["rel_path"] = result["rel_path"]
    entry["sha256"] = result["sha256"]
    return entry


def _release_processed(path: Path, folder: Path) -> str:
    """把已成功导入的 PDF 挪进 ``_imported/``，重名时加序号，绝不覆盖。"""
    target_dir = folder / PROCESSED_DIRNAME
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / path.name
    index = 1
    while target.exists():
        target = target_dir / ("%s (%d)%s" % (path.stem, index, path.suffix))
        index += 1
    shutil.move(str(path), str(target))
    return str(target)


def import_manual_directory(db, staging_dir, library_id: str, *, job_id: int | None = None,
                            manifest_path=None, move_processed: bool = False,
                            allow_single_page: bool = False, validator_backend=None,
                            template: str | None = None) -> dict:
    """把暂存目录里批量下载的 PDF 认领回作业并归档（Stage-3 入口桥）。

    匹配靠三样确定性证据，按可靠度递减：**暂存文件名**（``suggested_filename``
    由出口桥生成，DOI 小写 + ``/`` 换成 ``__``）、**PDF 内嵌 DOI / arXiv 侧栏**、
    **复合书目证据唯一命中**（标题 0.85 + 作者 + 年份，或 ISBN）。

    刻意不做的事：不联网、不按标题模糊搜 DOI、不在多命中时"猜一个"。多命中一律
    记为 ``AMBIGUOUS`` 交回人工——错归档比不归档贵得多。
    """
    from ..reporting import suggested_staging_filename

    library = db.get_library(library_id)
    if library is None:
        raise ArchiveError("E_LIBRARY_MISSING", library_id)
    root = Path(library["root_path"])
    if not root.is_dir():
        raise ArchiveError("E_LIBRARY_ROOT", str(root))
    folder = Path(staging_dir).expanduser()
    if not folder.is_dir():
        raise ArchiveError("E_STAGING_DIR", str(folder))

    if manifest_path:
        candidates = _candidates_from_manifest(manifest_path)
    else:
        candidates = _candidates_from_db(db, job_id=job_id)

    by_doi = {}
    by_filename = {}
    for candidate in candidates:
        doi = (candidate.target.doi or "").strip().lower()
        if not doi:
            continue
        by_doi.setdefault(doi, candidate)
        by_filename.setdefault(suggested_staging_filename(doi), candidate)

    pdfs = sorted((path for path in folder.glob("*.pdf") if path.is_file()),
                  key=lambda path: path.name.lower())
    items = []
    moved = []
    for path in pdfs:
        entry = _import_one(db, path, library_id, root, candidates, by_doi, by_filename,
                            allow_single_page=allow_single_page,
                            validator_backend=validator_backend, template=template)
        if entry["status"] == "SUCCESS" and move_processed:
            try:
                moved.append(_release_processed(path, folder))
                entry["released_to"] = moved[-1]
            except OSError as exc:  # noqa: BLE001 - 搬不动不影响已完成的归档
                entry["detail"] = (entry["detail"] + "; 迁移失败: %s" % exc).strip("; ")
        items.append(entry)

    counts = {}
    for entry in items:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
    return {"dir": str(folder), "library_id": library_id, "job_id": job_id,
            "manifest": str(manifest_path) if manifest_path else None,
            "candidate_count": len(candidates), "scanned": len(pdfs),
            "imported": counts.get("SUCCESS", 0), "counts": counts,
            "moved": moved, "items": items}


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
