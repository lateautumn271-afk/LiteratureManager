"""跨库迁移（ADR-0003 审批门）：先出计划，人点确认，再动磁盘。

分工和归档整理完全一致，也不打算另起一套：

1. ``plan_migration`` 只读——扫库、算目标路径、查冲突，把计划写成
   ``temp/ui_plans/migrate-<id>.json``，一个字节的文件都不动；
2. ``execute_migration`` 必须拿到 ``approved=True`` 才动，先把磁盘搬到新位置
   （同盘 ``os.replace`` / 跨盘 ``copy2`` + 大小与 SHA-256 校验后删源），
   全部就位后在**一个** SQLite 事务里改 ``files.library_id`` / ``rel_path``。

为什么要这么小心：这是本仓库少数几个会真的移动用户文件的动作。任何一步失败都
必须让磁盘和数据库回到动手之前的样子——宁可整批不做，也不许留下"旧库死链接 +
新库半个文件"。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..db import DatabaseError

#: 计划的存活时间。和 ``record_plan_approval`` 的默认 TTL 一致：半小时之内
#: 不去确认，那份计划里的路径就可能已经被别的动作改掉了。
PLAN_TTL_MINUTES = 30

#: 计划文件落在 ``temp/ui_plans`` 下——和归档整理的计划放在一起，同一套清理策略。
PLAN_DIRNAME = "ui_plans"
PLAN_PREFIX = "migrate-"

CHUNK = 1024 * 1024

#: 目标位置已经有同名文件时的后缀。与 ``naming.py`` 的 ``" [dup]"`` 思路一致，
#: 但这里是**跨库**搬运，文件名里不该突然多出一个 DOI（用户是"搬库"，不是"重命名"）。
DUP_SUFFIX = "_dup%d"


class CrossLibraryError(RuntimeError):
    """一次迁移失败：``code`` 是稳定错误码，``detail`` 可以直接展示给用户。"""

    def __init__(self, code: str, detail: str = "", *, extra: dict | None = None) -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail
        self.extra = dict(extra or {})


@dataclass
class _Move:
    src: Path
    dst: Path


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _norm(path) -> str:
    """用于"是否在根目录之内"的判断：Windows 上大小写不敏感，Linux 上敏感。"""
    return os.path.normcase(os.path.abspath(str(path)))


def _inside(path, root) -> bool:
    """``path`` 是否落在 ``root`` 之内（含 root 本身）。防路径穿越的唯一判据。"""
    candidate = _norm(path)
    base = _norm(root)
    try:
        return os.path.commonpath([candidate, base]) == base
    except ValueError:  # 不同盘符 → commonpath 直接抛
        return False


def _plan_path(paths, plan_id: str) -> Path:
    return Path(paths.temp) / PLAN_DIRNAME / ("%s%s.json" % (PLAN_PREFIX, plan_id))


def _digest(payload: dict) -> str:
    """计划摘要：覆盖"搬哪些文件、搬到哪"，不含时间戳——同一份计划摘要恒定。"""
    core = {
        "target_library_id": payload.get("target_library_id"),
        "actions": payload.get("actions") or [],
    }
    blob = json.dumps(core, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def _unique_id() -> str:
    return uuid.uuid4().hex[:16]


def _library_root(database, library_id: str) -> tuple:
    """``(库记录, 根目录)``；库不存在抛 ``E_LIBRARY_MISSING``。"""
    record = database.get_library(library_id)
    if not record:
        raise CrossLibraryError("E_LIBRARY_MISSING", library_id)
    root = str(record.get("root_path") or "")
    if not root:
        raise CrossLibraryError("E_LIBRARY_ROOT", library_id)
    return record, Path(root)


def _work_files(database, work_id: int) -> list:
    """该文献关联的全部文件记录（含所在库与相对路径）。"""
    try:
        rows = database.list_work_files(work_id=work_id)
    except TypeError:  # 旧签名只接受位置参数
        rows = database.list_work_files(work_id)
    return [dict(row) for row in rows or []]


def _resolve_target_rel(target_root: Path, taken: set, src_record: dict) -> tuple:
    """给一个源文件算出在目标库里的相对路径。

    返回 ``(dst_rel, action_type, reason)``：

    * ``("move", "")`` —— 可以直接搬；
    * ``("skip", "E_TARGET_IDENTICAL")`` —— 目标位置已有**同哈希**文件，搬过去
      只会产生第二份一模一样的副本，跳过并在 ``warnings`` 里说清楚；
    * ``("move", "E_TARGET_STALE_RECORD")`` —— 数据库里有记录但磁盘上没有（死链接），
      让位给这次迁移，同时留一条 warning；
    * 其余冲突一律加 ``_dup<N>`` 后缀避碰，**绝不覆盖**。
    """
    rel = str(src_record.get("rel_path") or "").replace("\\", "/").lstrip("/")
    if not rel:
        return "", "skip", "E_FILE_REL_PATH"
    src_sha = str(src_record.get("sha256") or "")
    candidate = rel
    index = 0
    while True:
        dst = target_root / candidate
        in_db = candidate.casefold() in taken
        exists = dst.exists()
        if not exists and not in_db:
            return candidate, "move", ""
        if exists and src_sha:
            try:
                if dst.is_file() and _sha256(dst) == src_sha:
                    return candidate, "skip", "E_TARGET_IDENTICAL"
            except OSError:
                pass
        if in_db and not exists:
            return candidate, "move", "E_TARGET_STALE_RECORD"
        index += 1
        if index > 999:
            return "", "skip", "E_TARGET_EXISTS"
        stem, dot, suffix = candidate.rpartition(".")
        if not dot:
            stem, suffix = candidate, ""
        base = re.sub(r"_dup\d+$", "", stem)
        candidate = "%s_dup%d%s" % (base, index, ("." + suffix) if suffix else "")


def plan_migration(database, paths, *, target_library_id: str,
                   work_keys=None, job_id=None) -> dict:
    """只读生成一份跨库迁移计划；不移动、不删除、不写库。"""
    target_id = str(target_library_id or "").strip()
    if not target_id:
        raise CrossLibraryError("E_TARGET_REQUIRED", "target_library_id is required")
    target_record, target_root = _library_root(database, target_id)
    # 目标库"已占用的相对路径"预先算一次：计划阶段是只读的，而且逐文件去查库
    # 会把 1,000 篇的规划变成上万次 SQL。
    try:
        taken = {str(row.get("rel_path") or "").replace("\\", "/").casefold()
                 for row in database.list_library_files(target_id)}
    except DatabaseError:
        taken = set()

    keys: list[str] = []
    for key in work_keys or ():
        text = str(key or "").strip()
        if text and text not in keys:
            keys.append(text)
    if not keys and job_id is not None:
        try:
            numeric = int(job_id)
        except (TypeError, ValueError):
            raise CrossLibraryError("E_JOB_ID", str(job_id)) from None
        for item in database.list_job_items(numeric) or []:
            key = str(dict(item).get("doi_key") or "").strip()
            if key and key not in keys:
                keys.append(key)
    if not keys:
        raise CrossLibraryError("E_PLAN_EMPTY", "no work_keys and no job items")

    actions: list[dict] = []
    warnings: list[dict] = []
    roots: dict = {target_id: str(target_root)}
    total_files = 0
    total_bytes = 0
    movable = 0
    skipped = 0

    for key in keys:
        work = database.get_work_by_key(key)
        if not work:
            skipped += 1
            actions.append({"work_key": key, "work_id": None, "title": "",
                            "source_library_id": "", "target_library_id": target_id,
                            "action_type": "skip", "reason": "E_WORK_NOT_FOUND",
                            "files": []})
            warnings.append({"work_key": key, "code": "E_WORK_NOT_FOUND",
                             "detail": "这个 work_key 在库里没有对应文献"})
            continue
        work = dict(work)
        rows = _work_files(database, int(work["id"]))
        files: list[dict] = []
        sources: set = set()
        for row in rows:
            src_library = str(row.get("library_id") or "")
            if src_library == target_id:
                continue  # 已经在目标库，不算工作量
            if not src_library:
                continue
            try:
                _src_record, src_root = _library_root(database, src_library)
            except CrossLibraryError:
                warnings.append({"work_key": key, "code": "E_LIBRARY_MISSING",
                                 "detail": src_library})
                continue
            roots.setdefault(src_library, str(src_root))
            sources.add(src_library)
            src_path = src_root / str(row.get("rel_path") or "")
            dst_rel, action_type, reason = _resolve_target_rel(
                target_root, taken, row)
            if action_type == "skip":
                files.append({"file_id": int(row["id"]),
                              "src_path": str(src_path), "dst_path": "",
                              "rel_path": str(row.get("rel_path") or ""),
                              "dst_rel": "", "action_type": "skip", "reason": reason,
                              "size_bytes": int(row.get("size_bytes") or 0),
                              "sha256": str(row.get("sha256") or "")})
                warnings.append({"work_key": key, "code": reason,
                                 "detail": str(row.get("rel_path") or "")})
                continue
            if reason == "E_TARGET_STALE_RECORD":
                warnings.append({"work_key": key, "code": reason,
                                 "detail": dst_rel})
            size = int(row.get("size_bytes") or 0)
            if not size and src_path.exists():
                try:
                    size = src_path.stat().st_size
                except OSError:
                    size = 0
            files.append({"file_id": int(row["id"]),
                          "src_path": str(src_path),
                          "dst_path": str(target_root / dst_rel),
                          "rel_path": str(row.get("rel_path") or ""),
                          "dst_rel": dst_rel, "action_type": "move",
                          "reason": "", "size_bytes": size,
                          "sha256": str(row.get("sha256") or "")})
        if not files:
            skipped += 1
            actions.append({"work_key": key, "work_id": int(work["id"]),
                            "title": str(work.get("title") or ""),
                            "source_library_id": ",".join(sorted(sources)),
                            "target_library_id": target_id,
                            "action_type": "skip", "reason": "E_NO_MOVABLE_FILES",
                            "files": []})
            continue
        moving = [item for item in files if item["action_type"] == "move"]
        for item in moving:
            total_files += 1
            total_bytes += item["size_bytes"]
        if moving:
            movable += 1
        else:
            skipped += 1
        actions.append({
            "work_key": key,
            "work_id": int(work["id"]),
            "title": str(work.get("title") or ""),
            "source_library_id": (",".join(sorted(sources)) or ""),
            "target_library_id": target_id,
            "action_type": "move" if moving else "skip",
            "reason": "" if moving else "E_TARGET_IDENTICAL",
            "files": files,
        })

    plan = {
        "plan_id": _unique_id(),
        "kind": "migrate",
        "created_at": int(time.time()),
        "target_library_id": target_id,
        "target_library_name": str(target_record.get("name") or target_id),
        "target_root": str(target_root),
        "library_roots": roots,
        "total_works": len(actions),
        "movable_works": movable,
        "skipped_works": skipped,
        "total_files": total_files,
        "total_bytes": total_bytes,
        "actions": actions,
        "warnings": warnings,
    }
    plan["plan_sha256"] = _digest(plan)
    _write_plan(paths, plan)
    return plan


def _write_plan(paths, plan: dict) -> None:
    target = _plan_path(paths, plan["plan_id"])
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(plan, ensure_ascii=False, indent=2, sort_keys=True)
    # 先写临时名再 replace：半份计划文件比没有计划更糟，它会被 execute 读到。
    staging = target.with_suffix(".json.part")
    staging.write_text(payload + "\n", encoding="utf-8")
    os.replace(staging, target)


def _load_plan(paths, plan_id: str) -> dict:
    plan_id = str(plan_id or "").strip()
    if not plan_id or "/" in plan_id or "\\" in plan_id or ".." in plan_id:
        raise CrossLibraryError("E_PLAN_INVALID", plan_id)
    target = _plan_path(paths, plan_id)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        raise CrossLibraryError("E_PLAN_MISSING", plan_id) from None
    try:
        plan = json.loads(raw)
    except ValueError:
        raise CrossLibraryError("E_PLAN_INVALID", plan_id) from None
    if not isinstance(plan, dict) or plan.get("kind") != "migrate":
        raise CrossLibraryError("E_PLAN_INVALID", plan_id)
    created = int(plan.get("created_at") or 0)
    if created and (time.time() - created) > PLAN_TTL_MINUTES * 60:
        try:
            target.unlink()
        except OSError:
            pass
        raise CrossLibraryError("E_PLAN_EXPIRED",
                             "计划已超过 %d 分钟，请重新生成" % PLAN_TTL_MINUTES)
    if _digest(plan) != str(plan.get("plan_sha256") or ""):
        raise CrossLibraryError("E_PLAN_TAMPERED", plan_id)
    return plan


def _move_file(src: Path, dst: Path) -> str:
    """把 ``src`` 搬到 ``dst``，返回实际用的方式（``replace`` / ``copy``）。

    同盘 ``os.replace`` 是原子且零拷贝；跨盘会抛 ``EXDEV``（Windows 上是
    ``WinError 17``），那时才退化成 ``copy2`` + 大小与 SHA-256 校验 + 删源。
    校验不过就把拷贝出来的目标删掉并抛错——绝不能留下一个"看起来搬完了"的半份。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        raise CrossLibraryError("E_SOURCE_MISSING", str(src))
    if dst.exists():
        raise CrossLibraryError("E_TARGET_EXISTS", str(dst))
    try:
        os.replace(src, dst)
        return "replace"
    except OSError as exc:
        cross_device = getattr(exc, "winerror", None) == 17 or exc.errno == 18  # EXDEV
        if not cross_device:
            raise
    shutil.copy2(src, dst)
    try:
        if dst.stat().st_size != src.stat().st_size:
            raise CrossLibraryError("E_COPY_SIZE", str(dst))
        if _sha256(dst) != _sha256(src):
            raise CrossLibraryError("E_COPY_HASH", str(dst))
    except Exception:
        try:
            dst.unlink()
        except OSError:
            pass
        raise
    try:
        src.unlink()
    except OSError as exc:
        raise CrossLibraryError("E_SOURCE_UNLINK", str(exc)) from None
    return "copy"


def _rollback(moves: list) -> list:
    """把已经搬过去的文件倒序搬回来；返回搬不回来的那些（供 warnings 用）。"""
    failures: list = []
    for move in reversed(list(moves)):
        try:
            if move.dst.exists() and not move.src.exists():
                _move_file(move.dst, move.src)
        except Exception as exc:  # noqa: BLE001 - 回滚失败必须继续尝试其它文件
            failures.append({"src": str(move.src), "dst": str(move.dst),
                             "code": getattr(exc, "code", type(exc).__name__)})
    return failures


def execute_migration(database, paths, *, plan_id: str, approved: bool = False,
                      plan_sha256: str | None = None) -> dict:
    """执行一份迁移计划。``approved`` 必须是布尔 ``True``——ADR-0003 的审批门。"""
    if approved is not True:
        raise CrossLibraryError("E_APPROVAL_REQUIRED",
                             "迁移文件必须显式审批：请传 approved=true")
    plan = _load_plan(paths, plan_id)
    if plan_sha256 and str(plan_sha256) != str(plan.get("plan_sha256") or ""):
        raise CrossLibraryError("E_PLAN_TAMPERED", "plan_sha256 mismatch")

    target_id = str(plan.get("target_library_id") or "")
    _record, target_root = _library_root(database, target_id)
    roots = {str(key): Path(value)
             for key, value in (plan.get("library_roots") or {}).items()}
    roots[target_id] = target_root

    moves: list = []
    migrated_files = 0
    moved_works: set = set()
    skipped_works = int(plan.get("skipped_works") or 0)
    errors: list = []
    db_rows: list = []

    try:
        for action in plan.get("actions") or []:
            if action.get("action_type") != "move":
                continue
            touched = False
            for item in action.get("files") or []:
                if item.get("action_type") != "move":
                    continue
                src = Path(str(item.get("src_path") or ""))
                dst = Path(str(item.get("dst_path") or ""))
                src_root = roots.get(str(action.get("source_library_id") or "").split(",")[0])
                # 计划文件是明文，可能被手改：执行前再验一次路径归属。
                if src_root is not None and not _inside(src, src_root):
                    raise CrossLibraryError("E_PATH_ESCAPE", str(src))
                if not _inside(dst, target_root):
                    raise CrossLibraryError("E_PATH_ESCAPE", str(dst))
                _move_file(src, dst)
                moves.append(_Move(src, dst))
                migrated_files += 1
                touched = True
                db_rows.append((int(item["file_id"]), str(item.get("dst_rel") or "")))
            if touched:
                moved_works.add(str(action.get("work_key") or ""))
    except CrossLibraryError as exc:
        failures = _rollback(moves)
        raise CrossLibraryError(exc.code, exc.detail,
                             extra={"failed": True, "errors": failures}) from None
    except OSError as exc:
        failures = _rollback(moves)
        raise CrossLibraryError("E_OP_FAILED", "%s: %s" % (type(exc).__name__, exc),
                             extra={"failed": True, "errors": failures}) from None

    try:
        with database.tx() as conn:
            for file_id, dst_rel in db_rows:
                if not database.move_file_to_library(file_id, target_id, dst_rel,
                                                     conn=conn):
                    raise CrossLibraryError("E_FILE_RECORD_MISSING", str(file_id))
    except CrossLibraryError:
        failures = _rollback(moves)
        raise CrossLibraryError("E_DB_UPDATE", "数据库更新失败，文件已回滚",
                             extra={"errors": failures}) from None
    except DatabaseError as exc:
        failures = _rollback(moves)
        raise CrossLibraryError("E_DB_UPDATE", str(getattr(exc, "code", "")),
                             extra={"errors": failures}) from None
    except Exception as exc:  # noqa: BLE001 - 事务失败必须回滚磁盘
        failures = _rollback(moves)
        raise CrossLibraryError("E_DB_UPDATE", type(exc).__name__,
                             extra={"errors": failures}) from None

    try:
        _plan_path(paths, str(plan.get("plan_id"))).unlink()
    except OSError:
        pass

    return {
        "ok": True,
        "plan_id": str(plan.get("plan_id") or ""),
        "target_library_id": target_id,
        "target_library_name": str(plan.get("target_library_name") or target_id),
        "migrated_works": len([key for key in moved_works if key]),
        "migrated_files": migrated_files,
        "skipped_works": skipped_works,
        "failed": 0,
        "errors": errors,
    }
