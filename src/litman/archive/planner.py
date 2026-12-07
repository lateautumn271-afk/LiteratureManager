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

#: How many actions share one audit-row transaction and one rel_path commit.
#: Small enough that a crash costs at most this many rows of uncertainty, large
#: enough that 1,248 moves stop costing 3,700+ fsyncs on exFAT.
APPLY_BATCH = 200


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


def apply_plan(db, plan: dict, approval_id: str, *, on_progress=None,
               cancel_event=None, batch_size: int | None = None) -> dict:
    """Consume the approval, then execute with per-action hash re-checks.

    Wave 12 changes what a plan costs, not what it guarantees:

    * ``MOVE`` may reuse ``files.sha256`` when ``(size_bytes, mtime_ns)`` still
      match the disk — a full read of 15k PDFs was the single most expensive part
      of a plan. ``DELETE`` and ``REPLACE`` always hash in full: they destroy
      data, and "probably unchanged" is not a standard for that.
    * The audit rows for one batch go in together and the ``rel_path`` updates
      come back together, so 1,248 moves cost a handful of fsyncs instead of
      3,700+ on exFAT. The disk write itself is still per action, and the batch
      boundary is where cancellation is observed — so whatever is committed is
      exactly what is on disk.
    * ``cancel_event`` stops between actions. Everything already moved stays
      moved and stays recorded; the rest is untouched.
    """
    if compute_plan_sha256(plan) != plan.get("plan_sha256"):
        raise PlanError("E_PLAN_TAMPERED", "plan digest mismatch")
    if not approval_id:
        raise PlanError("E_APPROVAL_REQUIRED", "--approval is mandatory; no --yes shortcut")
    db.verify_and_consume_approval(approval_id, plan["plan_sha256"], plan["library_id"])

    library = db.get_library(plan["library_id"])
    if library is None:
        raise PlanError("E_LIBRARY_MISSING", plan["library_id"])
    root = Path(library["root_path"])
    library_id = plan["library_id"]
    rows = {row["rel_path"]: row for row in db.list_library_files(library_id)}
    #: rel_path -> occupying file, so a doomed MOVE is refused *before* the disk
    #: is touched instead of after (the old code moved first, then moved back).
    occupied = set(rows)
    actions = plan["actions"]
    total = len(actions)
    size = max(1, int(batch_size or APPLY_BATCH))
    executed: list = []
    cancelled = False
    reconcile: list = []

    def publish(current: str | None = None) -> None:
        if on_progress is None:
            return
        try:
            on_progress({"phase": "apply", "done": len(executed), "total": total,
                         "current_item": current})
        except Exception:  # noqa: BLE001 - a progress callback must never break an apply
            pass

    for start in range(0, total, size):
        if cancel_event is not None and cancel_event.is_set():
            cancelled = True
            break
        batch = actions[start:start + size]
        op_ids = db.prepare_file_operations([{
            "action": action["op_type"],
            "library_id": library_id,
            "target_path": action["target_path"] or action["source_path"],
            "source_sha256": action["expected_source_sha256"],
            "expected_sha256": action["expected_target_sha256"],
        } for action in batch])
        done: list = []
        touched = 0
        try:
            for action, op_id in zip(batch, op_ids):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                source = Path(action["source_path"])
                target = Path(action["target_path"]) if action["target_path"] else None
                assert_inside(root, source)
                if target is not None:
                    assert_inside(root, target)
                old_rel = _rel(source, root)
                new_rel = _rel(target, root) if target is not None else old_rel
                _verify_source(action, source, rows.get(old_rel))
                if target is not None and action["op_type"] == "REPLACE":
                    _verify_sha(target, action["expected_target_sha256"])
                # MOVE 绝不覆盖已存在的目标：计划生成后可能有人放了同名文件（TOCTOU），
                # 计划本身也可能被手工改过。这里用内存里的占位集合判断，等价于
                # files(library_id, rel_path) 的 UNIQUE 约束，但发生在磁盘写之前。
                if action["op_type"] == "MOVE" and new_rel != old_rel:
                    if new_rel in occupied:
                        raise PlanError("E_TARGET_EXISTS",
                                        "target is already registered: %s" % new_rel)
                    if target is not None and target.exists() \
                            and target.resolve() != source.resolve():
                        raise PlanError("E_TARGET_EXISTS",
                                        "target already exists: %s" % target)

                if action["op_type"] == "DELETE":
                    source.unlink()
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(source, target)
                occupied.discard(old_rel)
                occupied.add(new_rel)
                done.append({"action": action, "op_id": op_id,
                             "old_rel": old_rel, "new_rel": new_rel})
                touched += 1
        except PlanError:
            reconcile.extend(_collect_failures(db, library_id, done))
            _abort_batch(db, op_ids[touched:])
            executed.extend(_public_actions(done))
            raise
        except OSError as exc:
            reconcile.extend(_collect_failures(db, library_id, done))
            _abort_batch(db, op_ids[touched:])
            executed.extend(_public_actions(done))
            raise PlanError("E_OP_FAILED", "%s: %s" % (batch[touched]["op_type"]
                                                       if touched < len(batch) else "?",
                                                       exc)) from exc
        failures = _sync_batch(db, library_id, done)
        _abort_batch(db, op_ids[touched:])
        executed.extend(_public_actions(done))
        if failures:
            reconcile.extend(failures)
            _raise_for_failure(failures[0])
        publish(executed[-1]["target"] if executed else None)
        if cancelled:
            break

    return {"executed": executed, "count": len(executed), "total": total,
            "cancelled": cancelled, "remaining": max(0, total - len(executed)),
            "reconcile": [{"op_id": item["op_id"],
                           "target": item["action"]["target_path"]}
                          for item, _exc in reconcile],
            "plan_sha256": plan["plan_sha256"]}


def _raise_for_failure(failure) -> None:
    """Turn a refused DB write back into the error the caller already knows.

    The old code moved the file first and moved it back when the UNIQUE
    constraint fired. The pre-check in the loop now catches that case before the
    write, but a real database error can still happen after it; then the disk
    change is undone rather than left describing a row that was rolled back.
    """
    item, exc = failure
    action = item["action"]
    if action["op_type"] == "MOVE":
        source = Path(action["source_path"])
        target = Path(action["target_path"])
        try:
            if target.exists() and not source.exists():
                os.replace(target, source)
        except OSError:
            pass
    if isinstance(exc, sqlite3.IntegrityError):
        raise PlanError("E_TARGET_EXISTS",
                        "target is already registered: %s" % item["new_rel"]) from exc
    raise PlanError("E_OP_FAILED", "%s: %s" % (action["op_type"], exc)) from exc


def _collect_failures(db, library_id: str, done: list) -> list:
    """Sync a batch that is about to be abandoned, keeping its failures."""
    return _sync_batch(db, library_id, done)


def _public_actions(done: list) -> list:
    return [{"op_type": item["action"]["op_type"], "source": item["action"]["source_path"],
             "target": item["action"]["target_path"]} for item in done]


def _sync_batch(db, library_id: str, done: list) -> list:
    """Write the ``rel_path`` moves and COMMITTED statuses of a batch at once.

    One transaction for the whole batch, one ``SAVEPOINT`` per item: a single
    failure marks that item ``NEEDS_RECONCILIATION`` without discarding the rows
    of its neighbours, so the database ends up describing exactly the files this
    batch really moved.
    """
    failures: list = []
    if not done:
        return failures
    with db.tx() as conn:
        for item in done:
            conn.execute("SAVEPOINT lm_op")
            try:
                if item["action"]["op_type"] == "DELETE":
                    db.delete_file_record(library_id, item["old_rel"], conn=conn)
                elif item["action"]["op_type"] == "MOVE":
                    db.move_file_record(library_id, item["old_rel"], item["new_rel"], conn=conn)
                db.commit_file_operation(item["op_id"], status="COMMITTED", conn=conn)
            except (sqlite3.Error, DatabaseError) as exc:
                conn.execute("ROLLBACK TO lm_op")
                conn.execute("RELEASE lm_op")
                try:
                    db.commit_file_operation(item["op_id"], status="NEEDS_RECONCILIATION",
                                             conn=conn)
                except (sqlite3.Error, DatabaseError):
                    pass
                failures.append((item, exc))
            else:
                conn.execute("RELEASE lm_op")
    return failures


def _abort_batch(db, op_ids: list) -> None:
    """Mark audit rows for actions we never attempted; nothing touched the disk."""
    if not op_ids:
        return
    with db.tx() as conn:
        for op_id in op_ids:
            conn.execute("UPDATE file_operations SET status = 'ABORTED', updated_at = ?"
                         " WHERE op_id = ? AND status = 'PREPARED'", (_now(), op_id))


def _verify_source(action: dict, source: Path, link: dict | None) -> None:
    """Prove the source has not drifted since planning.

    ``DELETE``/``REPLACE`` always read the file. ``MOVE`` may trust the database
    when ``(sha256, size_bytes, mtime_ns)`` all still line up with the disk: the
    hash is the same one, measured on the same bytes, untouched since.
    """
    expected = action.get("expected_source_sha256")
    if expected is None:
        return
    if not source.exists():
        raise PlanError("E_TARGET_DRIFT", "missing: %s" % source)
    if action["op_type"] not in DESTRUCTIVE and _hash_is_current(source, link, expected):
        return
    if sha256_of(source) != expected:
        raise PlanError("E_TARGET_DRIFT", "hash changed: %s" % source)


def _hash_is_current(path: Path, link: dict | None, expected: str) -> bool:
    if not link or (link.get("sha256") or "") != expected:
        return False
    mtime_ns = link.get("mtime_ns")
    if not mtime_ns:
        return False
    try:
        info = path.stat()
    except OSError:
        return False
    return (int(info.st_size) == int(link.get("size_bytes") or -1)
            and int(info.st_mtime_ns) == int(mtime_ns))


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
                  template: str | None = None, strict_rename: bool = False,
                  on_progress=None, cancel_event=None) -> dict:
    """Move loose PDFs into <Class>/ folders; never rename a file that is home.

    Two behaviours share this function, because they are one policy with a switch:

    * ``strict_rename=False`` (default, "conservative"). A file already sitting in
      the right two-letter class folder whose name matches ``Author - Year -
      Title`` for the *same* work -- surname equal, year within one, title equal
      up to truncation or 85% word overlap -- is counted in
      ``skipped_unchanged`` instead of being renamed. On a real library that is
      the difference between 12 actions and 1,200 near-identical rewrites whose
      only effect is to churn the disk.
    * ``strict_rename=True`` keeps the pre-Wave-12 behaviour: only a path that
      resolves to itself is skipped.

    Loose PDFs at the root and files with unstructured names (``10.1016_...pdf``)
    are always organised -- there is nothing to preserve there.

    ``on_progress`` receives ``{"phase", "done", "total", "current_item"}`` and
    ``cancel_event`` is polled before every file; both exist so the HTTP layer can
    stream progress and stop, and both are ignored by the CLI.
    """
    from . import naming as naming_mod
    from . import metadata_guard

    library = db.get_library(library_id)
    if library is None:
        raise PlanError("E_LIBRARY_MISSING", library_id)
    root = Path(library["root_path"])
    if not root.is_dir():
        raise PlanError("E_LIBRARY_ROOT", str(root))

    conservative = not strict_rename and (template is None
                                          or template == naming_mod.DEFAULT_TEMPLATE)
    candidates = _collect_candidates(root, recursive, on_progress, cancel_event)
    total = len(candidates)
    _report(on_progress, {"phase": "analyze", "done": 0, "total": total,
                          "current_item": None})

    # One query, not one per candidate: ``plan_organize`` used to call
    # ``get_work_by_doi`` inside this loop (N+1 on a 15k library).
    registry: dict = {}
    for row in db.list_library_files(library_id):
        registry.setdefault(row["rel_path"], row)

    actions = []
    review = []
    skipped_unchanged = 0
    # 目标碰撞防护（Wave 10）：三张表分别回答"磁盘上有没有"、"库里有没有
    # 另一条记录占着"、"本次计划里是不是已经有人要去"。
    registered_rels = {_norm_rel_key(rel) for rel in registry}
    planned_targets: set = set()
    planned_rels: set = set()
    for index, path in enumerate(candidates, 1):
        if cancel_event is not None and cancel_event.is_set():
            raise PlanError("E_PLAN_CANCELLED", "cancelled after %d of %d" % (index - 1, total))
        rel = str(path.relative_to(root)).replace(os.sep, "/")
        _report(on_progress, {"phase": "analyze", "done": index, "total": total,
                              "current_item": rel})
        link = registry.get(rel)
        if link is None or link.get("work_id") is None:
            review.append({"path": str(path), "reason": "E_NOT_REGISTERED"})
            continue
        bib: dict = {}
        if link.get("bib_json"):
            try:
                bib = json.loads(link["bib_json"])
            except ValueError:
                bib = {}
        # The disk name is parsed once and used twice: to repair a missing
        # ``year`` below and for the Stage B guard further down.
        disk = metadata_guard.from_filename(rel)
        year = bib.get("year")
        if year is None and disk.year:
            # Wave 12.1, measured on the live library: 2,833 files in 遗传学 and
            # 324 in 生态学 were renamed from ``Abbas - 2021 - X.pdf`` to
            # ``Abbas - nd - X.pdf`` purely because ``bib_json`` had no year.
            # A gap in our own metadata is not evidence that the file's year is
            # wrong, so the disk name wins — unless it contradicts the surname,
            # in which case the guard (not the year) is the thing to fix.
            if metadata_guard.author_matches(
                    disk.author, link.get("first_author_family")) is not False:
                year = disk.year
        target = WorkTargetStub(title=link.get("title") or path.stem,
                                doi=link.get("doi"),
                                first_author_family=link.get("first_author_family"),
                                year=year)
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
        if conservative and _already_canonical(rel=rel, naming=naming, target=target,
                                               naming_mod=naming_mod):
            skipped_unchanged += 1
            continue
        # Stage B of the DOI guard: a file whose own name already says
        # "Ganel 2017 SVScore" must never be renamed after "Sharma 2018 OPAL"
        # just because a wrong DOI got attached upstream.
        verdict = metadata_guard.check(
            disk,
            metadata_guard.Record(author=target.first_author_family,
                                  year=target.year, title=target.title))
        if verdict.mismatch:
            review.append({"path": str(path), "reason": metadata_guard.CODE,
                           "target": str(destination), "detail": verdict.detail()})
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
            "expected_source_sha256": _digest_for(path, link),
            "expected_target_sha256": None,
            "work_doi": link.get("doi"),
        })
    plan = build_plan(db, library_id, "organize", actions, recursive=recursive)
    plan["review_required"] = review
    # 纯附加元数据：summary 里多一个计数，不改变已有键（审批哈希仍然精确）。
    plan.setdefault("summary", {})["skipped_unchanged"] = skipped_unchanged
    plan["plan_sha256"] = compute_plan_sha256(plan)
    return plan


#: How many entries the walk may pass between two ``phase="walk"`` reports. Small
#: enough that the bar moves on a slow exFAT volume, large enough to be free.
WALK_REPORT_EVERY = 50

#: Minimum characters a truncated title must keep before prefix matching is
#: allowed to call two titles the same.
TITLE_PREFIX_MIN = 24

#: Word-level overlap at or above this is "the same title, edited".
TITLE_OVERLAP = 0.85


def _report(on_progress, payload: dict) -> None:
    if on_progress is None:
        return
    try:
        on_progress(payload)
    except Exception:  # noqa: BLE001 - a UI callback must never break a plan
        pass


def _collect_candidates(root: Path, recursive: bool, on_progress, cancel_event) -> list:
    """Disk walk with a heartbeat: the phase that used to look like a hang.

    ``_walk_library`` in ``adoption`` reports every 50 files so the UI can show a
    count; the same courtesy here costs one callback per 50 directory entries and
    is what turns "0/0 for 90 seconds" into "walk · 8,400 scanned".
    """
    _report(on_progress, {"phase": "walk", "done": 0, "total": 0, "current_item": None})
    candidates: list = []
    seen = 0

    def note(path: Path) -> None:
        nonlocal seen
        seen += 1
        if seen % WALK_REPORT_EVERY == 0:
            _report(on_progress, {"phase": "walk", "done": seen, "total": 0,
                                  "current_item": path.name})

    if recursive:
        for current, dirnames, filenames in os.walk(root, followlinks=False):
            if cancel_event is not None and cancel_event.is_set():
                raise PlanError("E_PLAN_CANCELLED", "cancelled while walking")
            current_path = Path(current)
            dirnames[:] = [d for d in dirnames if not _is_reparse(current_path / d)
                           and d != ".staging"]
            if current_path == root:
                continue
            for name in filenames:
                note(current_path / name)
                if name.lower().endswith(".pdf"):
                    candidates.append(current_path / name)
        for name in os.listdir(root):
            if name.lower().endswith(".pdf") and (root / name).is_file():
                candidates.append(root / name)
    else:
        for name in os.listdir(root):
            note(root / name)
            if name.lower().endswith(".pdf") and (root / name).is_file():
                candidates.append(root / name)
    _report(on_progress, {"phase": "walk", "done": seen, "total": seen,
                          "current_item": None})
    return sorted(candidates)


def _titles_agree(disk_title, target_title) -> bool:
    """Same title, allowing for the two ways a name legitimately differs."""
    from . import metadata_guard

    mine = metadata_guard.normalize_title(disk_title)
    theirs = metadata_guard.normalize_title(target_title)
    if not mine or not theirs:
        return False
    if mine == theirs:
        return True
    short, longer = (mine, theirs) if len(mine) <= len(theirs) else (theirs, mine)
    # ``MAX_COMPONENT`` truncation, and files renamed by an older template that
    # cut the title at the path limit.
    if len(short) >= TITLE_PREFIX_MIN and longer.startswith(short):
        return True
    # Symmetric overlap: appending "(preprint)" to a two-word title must not
    # count as "the same name", which a min-denominator score would call 1.0.
    similarity = metadata_guard.title_similarity(disk_title, target_title)
    return similarity is not None and similarity >= TITLE_OVERLAP


def _already_canonical(*, rel: str, naming, target, naming_mod) -> bool:
    """Is this file already where the plan would put it, under an equal name?

    Four conditions must all hold, and each one exists because of a real library:

    1. two segments, ``<XX>/<file>.pdf``, with ``<XX>`` the same class folder the
       naming rules picked (case-insensitive: Windows cannot tell ``Al`` from
       ``AL``, so neither may we);
    2. the file name parses as ``Author - Year - Title`` with all three parts —
       a DOI stem or a bare title has nothing to compare;
    3. the surname matches, including particles (``van Dijk`` == ``Dijk``) and
       diacritics (``Adiego-Pérez`` == ``Adiego-Perez``);
    4. the year is equal or one apart (epub 2013 vs print 2012), and the title
       agrees up to truncation or 85% word overlap.

    Anything else falls through to the normal MOVE: this predicate may only ever
    *avoid* work, never suppress a rename that would have improved the file.
    """
    from ..adoption.extract import parse_filename_identity
    from . import metadata_guard

    parts = rel.split("/")
    if len(parts) != 2:
        return False
    class_dir, filename = parts
    if len(class_dir) != naming_mod.DIR_CHARS:
        return False
    if class_dir.casefold() != naming.directory.casefold():
        return False
    if not filename.lower().endswith(".pdf"):
        return False
    parsed = parse_filename_identity(filename[:-4])
    if not (parsed.get("matched") and parsed.get("first_author_family")
            and parsed.get("year") and parsed.get("title")):
        return False
    if metadata_guard.author_matches(parsed["first_author_family"],
                                     target.first_author_family) is not True:
        return False
    # A ``None`` year on our side means "we never recorded one", not "the file's
    # year is wrong": the name on disk carries strictly more information than the
    # ``nd`` a rename would produce, so it cannot be the reason to rename.
    if target.year and abs(int(parsed["year"]) - int(target.year)) > 1:
        return False
    return _titles_agree(parsed["title"], target.title)


def _digest_for(path: Path, link: dict | None) -> str:
    """Reuse ``files.sha256`` when the file provably has not changed.

    Schema v3 records ``mtime_ns`` for exactly this: same size and same
    modification timestamp means the bytes behind the stored hash are the bytes
    on disk, so a plan over 15k files does not have to read 15k PDFs. Anything
    missing or different falls back to a real hash — never to a guess.
    """
    digest = (link or {}).get("sha256")
    if digest and link.get("mtime_ns"):
        try:
            info = path.stat()
        except OSError:
            return sha256_of(path)
        if (int(info.st_size) == int(link.get("size_bytes") or -1)
                and int(info.st_mtime_ns) == int(link["mtime_ns"])):
            return digest
    return sha256_of(path)


class WorkTargetStub:
    """Minimal target for naming a file that has no bibliographic metadata yet."""

    kind = "ARTICLE"

    def __init__(self, *, title: str, doi=None, first_author_family=None, year=None):
        self.title = title
        self.doi = doi
        self.first_author_family = first_author_family
        self.year = year
