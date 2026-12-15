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

from .. import text_utils as _text_utils
from ..db.database import EXTERNAL_ID_NAMESPACES, compute_work_fingerprint, is_work_key
from ..discovery.bib_record import extract_first_author_family
from ..validation import WorkTarget, validate_candidate
from ..validation.identity import (TITLE_MATCH_THRESHOLD, arxiv_sidebar_match,
                                   classify_identity, cjk_title_similarity, extract_dois)
from ..validation.pdf_tech import sha256_of, validate_pdf_technical
from . import metadata_guard
from . import naming as naming_mod
from . import planner as planner_mod
from . import zh_pinyin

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


# ------------------------------------------------------- V3.2 Wave 15 身份键
#
# 中文文献经常没有 DOI，而 ``job_items.doi_key`` 不可为空，那里存的是一个命名
# 空间键（``fp:`` / ``cstr:`` / ``cnki:`` / ``wanfang:`` / ``vip:``）。归档提交
# 是这条链上最要紧的一环：它必须能用**同一套**键回答"这篇是不是已经收过了"，
# 否则同一份 PDF 每导入一次就多出一行 ``works``，库越用越脏。

def _external_ids_from_bib(bib) -> dict:
    """``bib["external_ids"]`` 规范化：键去空白、值转字符串、空值丢弃。"""
    if not isinstance(bib, dict):
        return {}
    raw = bib.get("external_ids")
    if not isinstance(raw, dict):
        return {}
    out = {}
    for key, value in raw.items():
        key_text = str(key or "").strip()
        value_text = str(value or "").strip()
        if key_text and value_text:
            out[key_text] = value_text
    return out


def _bib_text(bib, field: str) -> str | None:
    if not isinstance(bib, dict):
        return None
    return str(bib.get(field) or "").strip() or None


def work_key_of(*, doi=None, external_ids=None, title=None,
                first_author_family=None, year=None) -> str | None:
    """A work's stable key: the DOI, a Chinese platform id, or its fingerprint.

    Order matters and is the same one :meth:`Database.upsert_work` uses: a real
    DOI always wins, then the strong Chinese identifiers (CSTR most specific),
    then the deterministic title/author/year fingerprint. ``None`` means "this
    record cannot be identified at all" — the caller must not invent a key.
    """
    normalised = str(doi or "").strip()
    if normalised and not is_work_key(normalised):
        return normalised.lower()
    for column, namespace in EXTERNAL_ID_NAMESPACES.items():
        value = str((external_ids or {}).get(column) or "").strip()
        if value:
            return "%s:%s" % (namespace, value)
    return compute_work_fingerprint(title=title, first_author_family=first_author_family,
                                    year=year)


def _lookup_work(db, key: str | None):
    """Resolve a work by any key shape, tolerating an older database facade."""
    text = str(key or "").strip()
    if not text:
        return None
    lookup = getattr(db, "get_work_by_key", None)
    if callable(lookup):
        found = lookup(text)
        if found is not None:
            return found
    if is_work_key(text):
        return None
    return db.get_work_by_doi(text)


def archive_verified(db, candidate_pdf, outcome, target: WorkTarget, library_id: str, *,
                     job_item_id: int | None = None, template: str | None = None,
                     bib: dict | None = None, work_key: str | None = None) -> dict:
    """Copy -> stage -> PREPARED -> os.replace -> single-tx DB writes -> SUCCESS.

    ``bib`` is the structured provenance payload from the discovery stage
    (ADR-0002); it is merged into ``works.bib_json`` so the identity of the
    metadata source survives archiving. It never overrides a non-empty ``isbn``.

    ``work_key`` is the pre-resolved namespaced identity (``fp:`` / ``cstr:`` …)
    for a work with no DOI. When omitted it is derived from ``target`` + ``bib``,
    so a Chinese PDF re-imported into the same library lands on the existing
    ``works`` row instead of creating a second one.
    """
    _require_verified(outcome)
    library = db.get_library(library_id)
    if library is None:
        raise ArchiveError("E_LIBRARY_MISSING", library_id)
    root = Path(library["root_path"])
    if not root.is_dir():
        raise ArchiveError("E_LIBRARY_ROOT", str(root))

    external_ids = _external_ids_from_bib(bib)
    key = (str(work_key or "").strip()
           or work_key_of(doi=target.doi, external_ids=external_ids, title=target.title,
                          first_author_family=target.first_author_family, year=target.year))

    # A work row alone does not mean this library already holds the bytes: the
    # discovery stage now persists work metadata (V2.10) before anything is
    # downloaded, so "same work" must be decided by the presence of a file link.
    existing = _lookup_work(db, key)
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
                                 bib=bib, conn=conn, external_ids=external_ids or None,
                                 abstract=_bib_text(bib, "abstract"),
                                 language=_bib_text(bib, "language"),
                                 fingerprint=key if str(key or "").startswith("fp:") else None)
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
            "sha256": staged_sha, "library_id": library_id, "work_key": key or None,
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
    """一条可归档目标：书目身份 + 它来自哪条 ``job_item``（没有则为 ``None``）。

    ``work_key`` / ``external_ids`` / ``suggested_filename`` 是 Wave 15 为无 DOI
    的中文文献加的：那边没有 DOI 可以回推，暂存文件名就是唯一的确定性证据，
    归档时也必须靠 ``work_key`` 才找得到已经存在的 ``works`` 行。
    """

    __slots__ = ("target", "job_item_id", "work_key", "external_ids",
                 "suggested_filename", "abstract", "language", "bib_extra")

    def __init__(self, target: WorkTarget, job_item_id=None, *, work_key=None,
                 external_ids=None, suggested_filename=None, abstract=None,
                 language=None, bib_extra=None) -> None:
        self.target = target
        self.job_item_id = job_item_id
        self.work_key = work_key
        self.external_ids = dict(external_ids or {})
        self.suggested_filename = suggested_filename
        self.abstract = abstract
        self.language = language
        #: Wave 35A：中文侧的书目细类（``doc_type`` / ``degree`` / ``institution`` /
        #: ``source_url`` / ``work_key``）。归档时必须原样写回 ``works.bib_json``，
        #: 否则一条"硕士论文"在 Stage-3 回收之后会变成一个没有任何细类信息的
        #: 普通著作，下次再导入就认不出它是学位论文了。
        self.bib_extra = {str(key): value for key, value in dict(bib_extra or {}).items()
                          if str(value or "").strip()}

    def bib_payload(self) -> dict:
        """Provenance for ``archive_verified(bib=…)`` — empty when nothing to say."""
        payload: dict = dict(self.bib_extra)
        if self.target.journal:
            payload.setdefault("journal", self.target.journal)
        if self.target.volume:
            payload.setdefault("volume", self.target.volume)
        if self.target.pages:
            payload.setdefault("pages", self.target.pages)
        if self.external_ids:
            payload["external_ids"] = dict(self.external_ids)
        if self.abstract:
            payload["abstract"] = self.abstract
        if self.language:
            payload["language"] = self.language
        return payload

    def label(self) -> str:
        """Human-readable identity for an ``AMBIGUOUS`` line."""
        if self.target.doi:
            return self.target.doi
        return self.work_key or self.target.title or "?"


def _year_of(item) -> int | None:
    """``bib_json`` 里的年份是 ``_merge_bib`` 落进去的，行本身没有 year 列。"""
    raw = item.get("year")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return _text_utils.extract_year(raw)
    blob = item.get("bib_json")
    if not blob:
        return None
    try:
        parsed = json.loads(blob)
    except (TypeError, ValueError):
        return None
    year = parsed.get("year") if isinstance(parsed, dict) else None
    if isinstance(year, int) and not isinstance(year, bool):
        return _text_utils.extract_year(year)
    return None


def _external_ids_of_item(item) -> dict:
    """``external_ids`` from the row column, the manifest field or ``bib_json``.

    Column wins, the other two only fill gaps — the same precedence the export
    bridge uses, so a round-tripped manifest lands on the identical work key.
    """
    merged: dict = {}
    direct = item.get("external_ids")
    for source in (_bib_external_ids(item.get("bib_json")), direct,
                   item.get("external_ids_json")):
        if not source:
            continue
        parsed = source
        if isinstance(source, str):
            try:
                parsed = json.loads(source)
            except (TypeError, ValueError):
                parsed = None
        if not isinstance(parsed, dict):
            continue
        for key, value in parsed.items():
            text = str(value or "").strip()
            if str(key or "").strip() and text:
                merged[str(key).strip()] = text
    return merged


def _bib_payload_of(item) -> dict:
    """清单行 / 库行 → 解析后的 ``bib_json``（没有就空字典，绝不再猜）。"""
    blob = item.get("bib_json") if isinstance(item, dict) else None
    if not blob:
        return {}
    try:
        parsed = json.loads(blob) if isinstance(blob, str) else blob
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _bib_external_ids(blob) -> dict:
    if not blob:
        return {}
    try:
        parsed = json.loads(blob)
    except (TypeError, ValueError):
        return {}
    raw = parsed.get("external_ids") if isinstance(parsed, dict) else None
    return raw if isinstance(raw, dict) else {}


def _target_from_item(item):
    """One candidate row → :class:`WorkTarget`; ``None`` when nothing is usable.

    A namespaced key (``cstr:…``, ``fp:…``) stored in ``doi_key`` is **not** a
    DOI: feeding it to the identity gate as ``target.doi`` would make every PDF
    that prints a real DOI look like a conflict. It is stripped here and carried
    separately as the candidate's ``work_key``.
    """
    raw = str(item.get("doi") or "").strip()
    doi = None if is_work_key(raw) else (raw or None)
    title = (str(item.get("title") or "").strip() or None)
    if not doi and not title:
        # 无 DOI 且无标题：没有任何可用于比对的证据，认领它就是猜。
        return None
    kind = item.get("kind")
    bib = _bib_payload_of(item)
    return WorkTarget(
        doi=doi,
        title=title,
        first_author_family=(str(item.get("first_author_family") or "").strip() or None),
        year=_year_of(item),
        kind=kind if kind in KINDS else "ARTICLE",
        isbn=(str(item.get("isbn") or "").strip() or None),
        edition=(str(item.get("edition") or "").strip() or None),
        # Wave 35A：中文条目的卷/页/授予单位只存在 ``bib_json`` 里，不取出来
        # 等于让身份闸门少三张牌，缺年份的学位论文永远判不过。
        journal=(str(bib.get("journal") or item.get("journal") or "").strip() or None),
        volume=(str(bib.get("volume") or item.get("volume") or "").strip() or None),
        pages=(str(bib.get("pages") or item.get("pages") or "").strip() or None),
        institution=(str(bib.get("institution") or item.get("institution") or "").strip()
                     or None),
    )


def _candidate_from_item(item):
    """Row → :class:`_Candidate`（含 Wave 15 的非 DOI 身份与文件名证据）。"""
    target = _target_from_item(item)
    if target is None:
        return None
    external_ids = _external_ids_of_item(item)
    key = str(item.get("work_key") or item.get("doi") or "").strip()
    if not key:
        key = work_key_of(doi=target.doi, external_ids=external_ids, title=target.title,
                          first_author_family=target.first_author_family, year=target.year)
    bib = _bib_payload_of(item)
    return _Candidate(
        target, item.get("job_item_id"),
        work_key=key or None,
        external_ids=external_ids,
        suggested_filename=(str(item.get("suggested_filename") or "").strip() or None),
        abstract=(str(item.get("abstract") or bib.get("abstract") or "").strip() or None),
        language=(str(item.get("language") or bib.get("language") or "").strip() or None),
        bib_extra={name: (bib.get(name) or item.get(name) or "")
                   for name in ("doc_type", "degree", "institution", "source_url",
                                "work_key", "issue", "raw_citation")},
    )


def _candidates_from_manifest(manifest_path) -> list:
    from ..reporting import MANIFEST_SCHEMA

    payload = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    schema = payload.get("schema")
    if schema != MANIFEST_SCHEMA:
        raise ArchiveError("E_MANIFEST_SCHEMA", "expected %s, got %r" % (MANIFEST_SCHEMA, schema))
    out = []
    for item in payload.get("items") or []:
        candidate = _candidate_from_item(item)
        if candidate is not None:
            out.append(candidate)
    return out


def _candidates_from_db(db, job_id=None) -> list:
    if job_id is not None:
        rows = db.list_unresolved_job_items(job_id=job_id)
    else:
        # 没给 --job 也没给 --manifest 时退化成"整库已知著作"，靠书目证据认领。
        # Wave 15：无 DOI 的中文著作也在候选里——它们的键是 ``fp:``/``cstr:``。
        rows = [dict(row) for row in db._conn.execute(
            "SELECT NULL AS job_item_id, doi, title, first_author_family, kind, isbn,"
            " edition, bib_json, abstract, language, fingerprint, external_ids_json"
            " FROM works ORDER BY doi IS NULL, doi").fetchall()]
    out = []
    for row in rows:
        candidate = _candidate_from_item(row)
        if candidate is not None:
            out.append(candidate)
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


#: 中文标题的 2-gram 相似度门槛——与身份闸门**同一个**常量。如果这里比闸门松，
#: 匹配阶段就会挑出一个 ``validate_candidate`` 必然判不过的候选，结果只是把
#: UNMATCHED 变成 NEED_REVIEW；两边同值，认领出来的候选才一定可以被证实。
CJK_TITLE_THRESHOLD = TITLE_MATCH_THRESHOLD


def _cjk_texts(tech) -> list:
    """Everything a Chinese title might be hiding in, computed once per PDF.

    "元数据标题 / 首页单行 / 连续 2–3 行窗口"——与 ``classify_identity`` 同一套
    取法。逐个候选重算这 200 多条文本是纯浪费：一个 6000 篇的库会因此慢上几十倍。
    """
    metadata = tech.metadata if isinstance(tech.metadata, dict) else {}
    texts = []
    if str(metadata.get("title") or "").strip():
        texts.append(str(metadata["title"]))
    lines = [line.strip() for line in (tech.text_sample or "").splitlines() if line.strip()][:80]
    texts.extend(lines)
    for size in (2, 3):
        for start in range(0, len(lines) - size + 1):
            texts.append(" ".join(lines[start:start + size]))
    return texts


def _cjk_title_score(target_title, texts) -> float:
    """Best 2-gram similarity between a candidate title and those texts.

    中文期刊首页常把标题折成两三行，只比单行会把分数砍半，所以按窗口取最大值。
    """
    best = 0.0
    for text in texts:
        score = cjk_title_similarity(target_title, text)
        if score is not None and score > best:
            best = score
    return best


def _year_evidence(corpus: str, year) -> bool:
    """年份是否出现在正文里；允许 ±1 年（online-first 与卷期印刷年跨年）。"""
    if not isinstance(year, int) or isinstance(year, bool):
        return False
    if str(year) in corpus:
        return True
    return 1000 <= year <= 2999 and (str(year - 1) in corpus or str(year + 1) in corpus)


def _corpus_folds(corpus: str) -> tuple:
    """``(folded, compact)`` corpus forms — computed once per PDF, not per candidate."""
    folded = metadata_guard.fold(corpus)
    return folded, "".join(folded.split())


def _author_evidence(target_author, tech, corpus: str, folds=None) -> bool | None:
    """第一作者是否与这份 PDF 对得上：``True`` / ``False`` / ``None``（判不了）。

    ``None`` 不是"不匹配"：一份中文 PDF 的首页可能只有拼音署名，而中文姓氏表
    只做单方向罗马化。只有拿到**同文种**的反证才算 ``False``。
    """
    name = str(target_author or "").strip()
    if not name:
        return None
    metadata = tech.metadata if isinstance(tech.metadata, dict) else {}
    embedded = str(metadata.get("author") or metadata.get("authors")
                   or metadata.get("creator") or "").strip()
    if embedded:
        verdict = metadata_guard.author_matches(name, embedded)
        if verdict is not None:
            return verdict
    folded, compact_corpus = folds or _corpus_folds(corpus)
    compact_name = "".join(metadata_guard.fold(name).split())
    if compact_name and compact_name in compact_corpus:
        return True
    found = zh_pinyin.extract_zh_surname(name)
    if found is not None and len(found[1]) >= 2 and found[1].casefold() in folded:
        return True
    return None


def _match_by_cjk_composite(tech, candidates) -> list:
    """无 DOI 候选的中文复合证据：2-gram 标题 + 第一作者 + 年份。

    只有三者都不反对才算命中：标题达到 :data:`CJK_TITLE_THRESHOLD`，第一作者
    没有反证（判不了时放行，与 ``metadata_guard`` 的保守方向一致），年份在正文
    里能找到。返回所有满足条件的候选——是否唯一由调用方决定，多命中一律记
    ``AMBIGUOUS``。
    """
    pool = [item for item in candidates
            if not item.target.doi and item.target.title
            and metadata_guard.has_cjk(item.target.title)]
    if not pool:
        # 英文候选已经由 classify_identity 判过了，这里不重复投票，也不必付
        # 任何文本切窗的代价。
        return []
    corpus = _pdf_corpus(tech)
    texts = _cjk_texts(tech)
    folds = _corpus_folds(corpus)
    out = []
    for item in pool:
        target = item.target
        if _cjk_title_score(target.title, texts) < CJK_TITLE_THRESHOLD:
            continue
        if _author_evidence(target.first_author_family, tech, corpus, folds) is False:
            continue
        if not _year_evidence(corpus, target.year):
            continue
        out.append(item)
    return out


def _match_candidate(path: Path, tech, candidates, by_doi: dict, by_filename: dict):
    """四级匹配：文件名 → PDF 内嵌 DOI/arXiv 侧栏 → 复合书目证据 → 中文 2-gram。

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
        pool = _match_by_cjk_composite(tech, candidates)
        matched_by = "cjk_composite"
    if not pool:
        return None, "", ""
    if len(pool) == 1:
        return pool[0], matched_by, ""

    # 多命中：先用复合证据收窄。正文里顺带引用了另一篇候选文献的 DOI 是常见的
    # 假阳性来源，标题/作者/年份三件套能把它筛掉。
    narrowed = _match_by_composite(tech, pool)
    if len(narrowed) == 1:
        return narrowed[0], matched_by + "+composite", ""
    return None, "", "AMBIGUOUS: " + ", ".join(sorted(item.label() for item in pool))


def _existing_archived(db, target: WorkTarget, library_id: str, root: Path, *,
                       work_key: str | None = None):
    """File links of the work this target already resolves to, if any."""
    work = _lookup_work(db, work_key)
    if work is None:
        work = _lookup_work(db, work_key_of(
            doi=target.doi, title=target.title,
            first_author_family=target.first_author_family, year=target.year))
    if work is None:
        return []
    links = db.list_work_files(work_id=work["id"], library_id=library_id)
    return [link for link in links if (root / link["rel_path"]).is_file()]


def _backfill_target(target, db, tech_metadata, *, work_key: str | None = None) -> tuple:
    """归档前只补空位：先 DB，再 PDF 内嵌属性（ADR-0002：查不到就空着）。

    ``archive_verified`` 要求标题与第一作者，裸 DOI 的 Stage-3 归档就卡在
    ``E_AUTHOR_MISSING``；但补全绝不等于编造——两个来源都没有就照旧报错。
    """
    patch: dict = {}
    filled: list = []
    title = str(getattr(target, "title", "") or "").strip()
    family = str(getattr(target, "first_author_family", "") or "").strip()
    year = getattr(target, "year", None)

    # 无 DOI 的中文条目没有 doi 可以查，改用它的命名空间键（fp:/cstr:/…）——
    # 否则一条只有 CSTR 的记录会因为"没有标题"在 E_AUTHOR_MISSING 上原地卡死。
    lookup_key = str(work_key or "").strip() or str(getattr(target, "doi", "") or "").strip()
    if lookup_key:
        try:
            work = _lookup_work(db, lookup_key)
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
    entry = {"file": path.name, "status": "", "doi": None, "work_key": None,
             "matched_by": "", "detail": "", "error_code": None, "rel_path": None,
             "job_item_id": None}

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
    target, _filled = _backfill_target(target, db, getattr(tech, "metadata", None),
                                       work_key=candidate.work_key)
    entry["doi"] = target.doi
    entry["work_key"] = candidate.work_key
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
    present = _existing_archived(db, target, library_id, root, work_key=candidate.work_key)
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
                                  job_item_id=candidate.job_item_id, template=template,
                                  bib=candidate.bib_payload() or None,
                                  work_key=candidate.work_key)
    except ArchiveError as exc:
        entry["status"] = "ERROR"
        entry["detail"] = exc.detail or exc.code
        entry["error_code"] = exc.code
        return entry

    entry["status"] = "SUCCESS"
    entry["rel_path"] = result["rel_path"]
    entry["sha256"] = result["sha256"]
    entry["work_key"] = result.get("work_key") or entry["work_key"]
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

    匹配靠四样确定性证据，按可靠度递减：**暂存文件名**（``suggested_filename``
    由出口桥生成：DOI 小写 + ``/`` 换成 ``__``；无 DOI 的中文条目用它的命名
    空间键 ``fp:``/``cstr:`` 走同一套规则）、**PDF 内嵌 DOI / arXiv 侧栏**、
    **复合书目证据唯一命中**（标题 0.85 + 作者 + 年份，或 ISBN）、**中文 2-gram
    复合证据**（标题重叠 ≥0.75 + 作者无反证 + 年份命中）。

    刻意不做的事：不联网、不按标题模糊搜 DOI、不在多命中时"猜一个"。多命中一律
    记为 ``AMBIGUOUS`` 交回人工——错归档比不归档贵得多。
    """
    from ..reporting import suggested_staging_filename, work_key_filename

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
        if doi:
            by_doi.setdefault(doi, candidate)
            by_filename.setdefault(suggested_staging_filename(doi), candidate)
            continue
        # 无 DOI：清单里的 ``suggested_filename`` 是最可靠的证据；没有它时用
        # ``work_key`` 按同一套 ``__`` 规则现算，两者大小写不敏感地并列索引。
        names = []
        if candidate.suggested_filename:
            names.append(candidate.suggested_filename)
        if candidate.work_key:
            names.append(work_key_filename(candidate.work_key))
        for name in names:
            key = str(name or "").strip().lower()
            if key:
                by_filename.setdefault(key, candidate)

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
