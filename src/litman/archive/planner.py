"""Two-phase archive plans: read-only preflight, one-shot approval, drift checks.

Nothing here writes to a library before ``db.verify_and_consume_approval`` returns.
Every planned action carries the hashes the executor must find on disk (A-10).
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from ..db import DatabaseError
from ..validation.pdf_tech import sha256_of

PLAN_VERSION = "lm.archive.plan.v1"
OP_TYPES = ("MOVE", "DELETE", "REPLACE")
DESTRUCTIVE = ("DELETE", "REPLACE")


class PlanError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def canonical(plan: dict) -> str:
    body = {k: v for k, v in plan.items() if k != "plan_sha256"}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_plan_sha256(plan: dict) -> str:
    return hashlib.sha256(canonical(plan).encode("utf-8")).hexdigest()


def _is_reparse(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        import stat as stat_mod
        info = path.stat(follow_symlinks=False)
        return bool(getattr(info, "st_file_attributes", 0) & getattr(
            stat_mod, "FILE_ATTRIBUTE_REPARSE_POINT", 0))
    except OSError:
        return True


def assert_inside(root: Path, candidate) -> Path:
    """Reject anything that escapes the library root or crosses a reparse point."""
    root_resolved = root.resolve(strict=True)
    resolved = Path(candidate).resolve(strict=True) if Path(candidate).exists() else \
        Path(candidate).resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise PlanError("E_PATH_ESCAPE", str(candidate))
    return resolved


def _walk_guard(root: Path) -> None:
    current = root
    parts = root.parts[1:]
    for part in parts:
        current = current / part
        if current.exists() and _is_reparse(current):
            raise PlanError("E_PATH_ESCAPE", "reparse point in path: %s" % current)


def build_plan(db, library_id: str, kind: str, actions: list, *, recursive: bool = False) -> dict:
    library = db.get_library(library_id)
    if library is None:
        raise PlanError("E_LIBRARY_MISSING", library_id)
    root = Path(library["root_path"])
    if not root.is_dir():
        raise PlanError("E_LIBRARY_ROOT", str(root))
    _walk_guard(root)

    normalised = []
    for action in actions:
        op_type = action.get("op_type")
        if op_type not in OP_TYPES:
            raise PlanError("E_OP_TYPE", str(op_type))
        source = Path(action["source_path"])
        resolved_source = assert_inside(root, source)
        target = action.get("target_path")
        resolved_target = assert_inside(root, target) if target else None
        normalised.append({
            "op_type": op_type,
            "source_path": str(resolved_source),
            "target_path": str(resolved_target) if resolved_target else None,
            "expected_source_sha256": action.get("expected_source_sha256"),
            "expected_target_sha256": action.get("expected_target_sha256"),
            "work_doi": (action.get("work_doi") or "").lower() or None,
        })

    plan = {
        "plan_version": PLAN_VERSION,
        "library_id": library_id,
        "kind": kind,
        "recursive": bool(recursive),
        "created_at": _now(),
        "actions": normalised,
        "summary": {
            "total": len(normalised),
            "by_type": {name: sum(1 for a in normalised if a["op_type"] == name) for name in OP_TYPES},
            "bytes": sum(Path(a["source_path"]).stat().st_size for a in normalised
                         if Path(a["source_path"]).exists()),
        },
    }
    plan["plan_sha256"] = compute_plan_sha256(plan)
    return plan


def write_plan(plan: dict, output) -> Path:
    path = Path(output)
    path.write_text(json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return path


def read_plan(path) -> dict:
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    expected = plan.get("plan_sha256")
    if not expected or expected != compute_plan_sha256(plan):
        raise PlanError("E_PLAN_TAMPERED", "plan digest mismatch")
    return plan


def _verify_sha(path: Path, expected: str | None) -> None:
    if expected is None:
        return
    if not path.exists():
        raise PlanError("E_TARGET_DRIFT", "missing: %s" % path)
    if sha256_of(path) != expected:
        raise PlanError("E_TARGET_DRIFT", "hash changed: %s" % path)


def apply_plan(db, plan: dict, approval_id: str) -> dict:
    """Consume the approval, then execute with per-action hash re-checks."""
    if compute_plan_sha256(plan) != plan.get("plan_sha256"):
        raise PlanError("E_PLAN_TAMPERED", "plan digest mismatch")
    if not approval_id:
        raise PlanError("E_APPROVAL_REQUIRED", "--approval is mandatory; no --yes shortcut")
    db.verify_and_consume_approval(approval_id, plan["plan_sha256"], plan["library_id"])

    library = db.get_library(plan["library_id"])
    if library is None:
        raise PlanError("E_LIBRARY_MISSING", plan["library_id"])
    root = Path(library["root_path"])

    executed = []
    for action in plan["actions"]:
        source = Path(action["source_path"])
        target = Path(action["target_path"]) if action["target_path"] else None
        assert_inside(root, source)
        if target is not None:
            assert_inside(root, target)
        _verify_sha(source, action["expected_source_sha256"])
        if target is not None and action["op_type"] == "REPLACE":
            _verify_sha(target, action["expected_target_sha256"])

        # MOVE 绝不覆盖已存在的目标：计划生成后可能有人放了同名文件（TOCTOU），
        # 计划本身也可能被手工改过。在写操作记录之前拒绝，不留脏 op。
        # REPLACE 不走这里——它带着 expected_target_sha256，替换是它的语义。
        if (action["op_type"] == "MOVE" and target is not None and target.exists()
                and target.resolve() != source.resolve()):
            raise PlanError("E_TARGET_EXISTS", "target already exists: %s" % target)

        op_id = db.prepare_file_operation(action["op_type"], plan["library_id"], str(target or source),
                                          source_sha256=action["expected_source_sha256"],
                                          expected_sha256=action["expected_target_sha256"])
        try:
            if action["op_type"] == "DELETE":
                source.unlink()
                db.delete_file_record(plan["library_id"], _rel(source, root))
            elif action["op_type"] in ("MOVE", "REPLACE"):
                target.parent.mkdir(parents=True, exist_ok=True)
                old_rel = _rel(source, root)
                new_rel = _rel(target, root)
                os.replace(source, target)
                if action["op_type"] == "MOVE":
                    try:
                        db.move_file_record(plan["library_id"], old_rel, new_rel)
                    except (sqlite3.IntegrityError, DatabaseError) as exc:
                        # 磁盘已动、库没动：尽力把文件放回去（仅当目标在、源已空），
                        # 标记待核对，然后以可读的 409 交出去，绝不漏成 500。
                        try:
                            if target.exists() and not source.exists():
                                os.replace(target, source)
                        except OSError:
                            pass
                        db.commit_file_operation(op_id, status="NEEDS_RECONCILIATION")
                        raise PlanError(
                            "E_TARGET_EXISTS",
                            "target is already registered: %s" % new_rel) from exc
        except OSError as exc:
            db.commit_file_operation(op_id, status="NEEDS_RECONCILIATION")
            raise PlanError("E_OP_FAILED", "%s: %s" % (action["op_type"], exc)) from exc
        db.commit_file_operation(op_id, status="COMMITTED")
        executed.append({"op_type": action["op_type"], "source": str(source),
                         "target": str(target) if target else None})

    return {"executed": executed, "count": len(executed), "plan_sha256": plan["plan_sha256"]}


def _norm_path_key(path: Path) -> str:
    """比较用的绝对路径键：Windows 折叠大小写与斜杠，其余平台保留原样。"""
    resolved = str(Path(path).resolve())
    return os.path.normcase(resolved) if os.name == "nt" else resolved


def _norm_rel_key(rel: str) -> str:
    """比较用的相对路径键：统一正斜杠，Windows 再折叠大小写。"""
    text = str(rel or "").replace("\\", "/")
    return text.casefold() if os.name == "nt" else text


def _rel(path: Path, root: Path) -> str:
    try:
        return str(path.resolve().relative_to(root.resolve())).replace(os.sep, "/")
    except ValueError:
        return str(path)


def plan_organize(db, library_id: str, *, recursive: bool = False,
                  template: str | None = None) -> dict:
    """Move loose PDFs at the library root into <Class>/ folders.

    Classified subdirectories are strictly read-only unless ``recursive`` is set,
    and even then the action list is the only thing that changes: nothing moves
    before an approval is consumed (A-24 / A-25).
    """
    from . import naming as naming_mod

    library = db.get_library(library_id)
    if library is None:
        raise PlanError("E_LIBRARY_MISSING", library_id)
    root = Path(library["root_path"])
    if not root.is_dir():
        raise PlanError("E_LIBRARY_ROOT", str(root))

    candidates = []
    if recursive:
        for current, dirnames, filenames in os.walk(root, followlinks=False):
            current_path = Path(current)
            dirnames[:] = [d for d in dirnames if not _is_reparse(current_path / d)
                           and d != ".staging"]
            if current_path == root:
                continue
            candidates.extend(current_path / name for name in filenames
                              if name.lower().endswith(".pdf"))
        candidates.extend(root / name for name in os.listdir(root)
                          if name.lower().endswith(".pdf") and (root / name).is_file())
    else:
        candidates = [root / name for name in os.listdir(root)
                      if name.lower().endswith(".pdf") and (root / name).is_file()]

    # Registry facts only: never invent an author to make a folder name.
    registry = {}
    for link in db.list_work_files(library_id=library_id):
        registry[link["rel_path"]] = link

    actions = []
    review = []
    skipped_unchanged = 0
    # 目标碰撞防护（Wave 10）：三张表分别回答"磁盘上有没有"、"库里有没有
    # 另一条记录占着"、"本次计划里是不是已经有人要去"。
    registered_rels = {_norm_rel_key(link["rel_path"]) for link in registry.values()}
    planned_targets: set = set()
    planned_rels: set = set()
    for path in sorted(candidates):
        rel = str(path.relative_to(root)).replace(os.sep, "/")
        link = registry.get(rel)
        if link is None:
            review.append({"path": str(path), "reason": "E_NOT_REGISTERED"})
            continue
        work = db.get_work_by_doi(link.get("doi")) if link.get("doi") else None
        bib = {}
        if work and work.get("bib_json"):
            try:
                bib = json.loads(work["bib_json"])
            except ValueError:
                bib = {}
        target = WorkTargetStub(title=(work or {}).get("title") or path.stem,
                                doi=link.get("doi"),
                                first_author_family=(work or {}).get("first_author_family"),
                                year=bib.get("year"))
        try:
            naming = naming_mod.build_name(target, template=template)
        except naming_mod.NamingError as exc:
            review.append({"path": str(path), "reason": exc.code})
            continue
        destination = root / naming.directory / naming.filename
        # 已经在规范位置：不产生自我 MOVE（15k 库上这才是绝大多数），并且要在
        # ``sha256_of`` 之前就跳过——那一步要读整个文件，是最贵的。
        # ``build_plan()`` 会把两侧都过 ``assert_inside()``（即 ``resolve()``），
        # 所以**只要解析后相等，计划里就一定是 ``source_path == target_path``**。
        # 典型反例：磁盘上是 ``Al/`` 而姓氏全大写 ``ALBERTI``，命名得到 ``AL/``，
        # 相对路径不等，但 Windows 解析回 ``Al/``——不在这里拦，就会输出 15 条
        # 原地不动却要审批的 MOVE（Wave 9.1 实测）。因此所有平台都用解析后相等。
        if rel == naming.relative_path or path.resolve() == destination.resolve():
            skipped_unchanged += 1
            continue
        # 目标已存在 / 已被占用 / 本次计划内重复：一律不生成 MOVE。覆盖别人的
        # 文件是数据丢失，而两条动作同去一处会让 apply 走到 UNIQUE 约束上。
        dest_key = _norm_path_key(destination)
        dest_rel_key = _norm_rel_key(naming.relative_path)
        src_rel_key = _norm_rel_key(rel)
        collision = (
            (destination.exists()
             and _norm_path_key(destination) != _norm_path_key(path))
            or (dest_rel_key in registered_rels and dest_rel_key != src_rel_key)
            or dest_key in planned_targets
            or dest_rel_key in planned_rels
        )
        if collision:
            review.append({"path": str(path), "reason": "E_TARGET_EXISTS",
                           "target": str(destination)})
            continue
        planned_targets.add(dest_key)
        planned_rels.add(dest_rel_key)
        actions.append({
            "op_type": "MOVE",
            "source_path": str(path),
            "target_path": str(destination),
            "expected_source_sha256": sha256_of(path),
            "expected_target_sha256": None,
            "work_doi": link.get("doi"),
        })
    plan = build_plan(db, library_id, "organize", actions, recursive=recursive)
    plan["review_required"] = review
    # 纯附加元数据：summary 里多一个计数，不改变已有键（审批哈希仍然精确）。
    plan.setdefault("summary", {})["skipped_unchanged"] = skipped_unchanged
    plan["plan_sha256"] = compute_plan_sha256(plan)
    return plan


class WorkTargetStub:
    """Minimal target for naming a file that has no bibliographic metadata yet."""

    kind = "ARTICLE"

    def __init__(self, *, title: str, doi=None, first_author_family=None, year=None):
        self.title = title
        self.doi = doi
        self.first_author_family = first_author_family
        self.year = year
