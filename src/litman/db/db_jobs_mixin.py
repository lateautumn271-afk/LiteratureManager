"""Jobs / approvals / file-operations / backup mixin for :class:`litman.db.Database`.

P2 Wave 49A 自 ``database.py`` 拆出；方法体保持原实现逐字不变。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .db_helpers import DatabaseError, ITEM_STATES


# -- dynamic helper dispatch (so mock.patch.object(database, ...) remains live) --

def _now() -> str:
    from . import database as _db_mod
    return _db_mod._now()


def _nullctx(conn):
    from . import database as _db_mod
    return _db_mod._nullctx(conn)


def _merge_bib(existing_json, year, incoming: dict) -> str:
    from . import database as _db_mod
    return _db_mod._merge_bib(existing_json, year, incoming)


def _merge_external_ids(existing_json, incoming: dict) -> str:
    from . import database as _db_mod
    return _db_mod._merge_external_ids(existing_json, incoming)


def _find_work_by_external_ids(conn, incoming: dict):
    from . import database as _db_mod
    return _db_mod._find_work_by_external_ids(conn, incoming)



class _JobsMixin:
    def create_job(self, library_id: str, kind: str, stage: str = "QUEUED") -> int:
        stamp = _now()
        with self.tx():
            try:
                cursor = self._conn.execute(
                    "INSERT INTO jobs (library_id, kind, stage, state, created_at, updated_at)"
                    " VALUES (?, ?, ?, 'PENDING', ?, ?)", (library_id, kind, stage, stamp, stamp))
            except sqlite3.IntegrityError as exc:
                raise DatabaseError("E_JOB_LIBRARY", str(exc)) from exc
        return int(cursor.lastrowid)

    def add_job_item(self, job_id: int, doi_key: str, source: str | None = None) -> int:
        stamp = _now()
        with self.tx():
            try:
                cursor = self._conn.execute(
                    "INSERT INTO job_items (job_id, doi_key, source, stage, state, updated_at)"
                    " VALUES (?, ?, ?, 'QUEUED', 'PENDING', ?)", (job_id, doi_key, source, stamp))
            except sqlite3.IntegrityError as exc:
                raise DatabaseError("E_JOB_ITEM_DUPLICATE", str(exc)) from exc
        return int(cursor.lastrowid)

    def update_item_stage(self, item_id: int, stage: str, *, state: str | None = None,
                          verified: bool = False, error_code: str | None = None) -> dict:
        if state is not None and state not in ITEM_STATES:
            raise DatabaseError("E_ITEM_STATE", state)
        if state == "SUCCESS" and not verified:
            raise DatabaseError("E_STAGE_SKIP",
                                "SUCCESS requires verification; DOWNLOADED is not SUCCESS")
        with self.tx():
            row = self._conn.execute(
                "SELECT state, attempts FROM job_items WHERE id = ?", (item_id,)).fetchone()
            if row is None:
                raise DatabaseError("E_ITEM_MISSING", str(item_id))
            self._conn.execute(
                "UPDATE job_items SET stage = ?, state = COALESCE(?, state), error_code = ?,"
                " updated_at = ? WHERE id = ?",
                (stage, state, error_code, _now(), item_id))
        return {"id": item_id, "stage": stage, "state": state or row["state"]}

    def get_job_summary(self, job_id: int) -> dict:
        rows = self._conn.execute(
            "SELECT state, COUNT(*) AS n FROM job_items WHERE job_id = ? GROUP BY state",
            (job_id,)).fetchall()
        counts = {row["state"]: row["n"] for row in rows}
        total = sum(counts.values())
        return {"job_id": job_id, "total": total, "by_state": counts,
                "verified_archived": "NOT_CHECKED"}

    def record_plan_approval(self, plan_sha256: str, library_id: str, action_summary: str,
                             *, ttl_minutes: int = 30) -> dict:
        if len(plan_sha256) != 64:
            raise DatabaseError("E_APPROVAL_PLAN", "plan_sha256 must be 64 hex chars")
        approval_id = uuid.uuid4().hex
        created = datetime.now(timezone.utc).replace(microsecond=0)
        expires = created + timedelta(minutes=ttl_minutes)
        with self.tx():
            self._conn.execute(
                "INSERT INTO approvals (approval_id, plan_sha256, library_id, action_summary,"
                " created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
                (approval_id, plan_sha256, library_id, action_summary,
                 created.isoformat().replace("+00:00", "Z"),
                 expires.isoformat().replace("+00:00", "Z")))
        return {"approval_id": approval_id, "expires_at": expires.isoformat().replace("+00:00", "Z")}

    def verify_and_consume_approval(self, approval_id: str, plan_sha256: str,
                                    library_id: str) -> dict:
        """One-shot: valid plan, valid library, not expired, not already consumed."""
        if not approval_id:
            raise DatabaseError("E_APPROVAL_MISSING", "approval id required")
        with self.tx():
            row = self._conn.execute(
                "SELECT plan_sha256, library_id, expires_at, consumed_at FROM approvals"
                " WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                raise DatabaseError("E_APPROVAL_UNKNOWN", approval_id)
            if row["plan_sha256"] != plan_sha256:
                raise DatabaseError("E_APPROVAL_PLAN_MISMATCH", "plan digest does not match")
            if row["library_id"] != library_id:
                raise DatabaseError("E_APPROVAL_LIBRARY_MISMATCH", "library does not match")
            if row["consumed_at"] is not None:
                raise DatabaseError("E_APPROVAL_CONSUMED", "approval already used")
            now = datetime.now(timezone.utc)
            expires = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
            if expires <= now:
                raise DatabaseError("E_APPROVAL_EXPIRED", row["expires_at"])
            self._conn.execute("UPDATE approvals SET consumed_at = ? WHERE approval_id = ?",
                               (_now(), approval_id))
        return {"approval_id": approval_id, "consumed": True}

    def prepare_file_operation(self, action: str, library_id: str, target_path: str,
                               *, source_sha256: str | None = None,
                               expected_sha256: str | None = None) -> str:
        return self.prepare_file_operations([{
            "action": action, "library_id": library_id, "target_path": target_path,
            "source_sha256": source_sha256, "expected_sha256": expected_sha256}])[0]

    def prepare_file_operations(self, specs: list) -> list:
        """Write a batch of ``PREPARED`` audit rows in one transaction.

        The rows must exist *before* the disk is touched: a crash between the
        write and the commit leaves a ``PREPARED`` row that
        :meth:`find_incomplete_operations` reports. Batching them costs nothing
        in safety (they are still all written before the first move) and saves
        one fsync per action.
        """
        stamp = _now()
        op_ids = []
        with self.tx():
            for spec in specs:
                op_id = uuid.uuid4().hex
                self._conn.execute(
                    "INSERT INTO file_operations (op_id, action, library_id, target_path,"
                    " source_sha256, expected_sha256, status, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, 'PREPARED', ?, ?)",
                    (op_id, spec["action"], spec["library_id"], str(spec["target_path"]),
                     spec.get("source_sha256"), spec.get("expected_sha256"), stamp, stamp))
                op_ids.append(op_id)
        return op_ids

    def commit_file_operation(self, op_id: str, *, status: str = "COMMITTED", conn=None) -> dict:
        if status not in ("COMMITTED", "ABORTED", "NEEDS_RECONCILIATION"):
            raise DatabaseError("E_OP_STATUS", status)
        own = conn is None
        ctx = self.tx() if own else _nullctx(conn)
        with ctx as active:
            cursor = active.execute(
                "UPDATE file_operations SET status = ?, updated_at = ? WHERE op_id = ?",
                (status, _now(), op_id))
            if cursor.rowcount != 1:
                raise DatabaseError("E_OP_MISSING", op_id)
        return {"op_id": op_id, "status": status}

    def find_incomplete_operations(self) -> list:
        rows = self._conn.execute(
            "SELECT op_id, action, library_id, target_path, source_sha256, expected_sha256,"
            " status FROM file_operations"
            " WHERE status IN ('PLANNED', 'PREPARED', 'NEEDS_RECONCILIATION')"
            " ORDER BY created_at").fetchall()
        return [dict(row) for row in rows]

    def backup_database(self, *, max_count: int = 5, max_total_bytes: int = 256 * 1024 * 1024) -> dict:
        """Online backup via sqlite3.backup(); rotates by count and total size."""
        if self._conn is None:
            raise DatabaseError("E_DB_CLOSED", "database is closed")
        target_dir = self.root / "backups"
        target_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = target_dir / ("litman-%s.sqlite3" % stamp)
        dest = sqlite3.connect(str(target))
        try:
            self._conn.backup(dest)
            dest.commit()
        except sqlite3.Error as exc:
            raise DatabaseError("E_BACKUP_FAILED", str(exc)) from exc
        finally:
            dest.close()  # Windows keeps the file locked while open
        size = target.stat().st_size
        self._conn.execute(
            "INSERT INTO backups (path, size_bytes, created_at, note) VALUES (?, ?, ?, ?)",
            (str(target), size, _now(), "online backup"))
        removed = self._rotate(target_dir, max_count=max_count, max_total_bytes=max_total_bytes)
        return {"path": str(target), "size_bytes": size, "rotated_out": removed}

    def _rotate(self, target_dir: Path, *, max_count: int, max_total_bytes: int) -> list:
        files = sorted(target_dir.glob("litman-*.sqlite3"), key=lambda p: p.stat().st_mtime_ns)
        removed = []
        total = sum(p.stat().st_size for p in files)
        while len(files) > max_count:
            victim = files.pop(0)
            total -= victim.stat().st_size
            victim.unlink(missing_ok=True)
            removed.append(victim.name)
        while files and total > max_total_bytes:
            victim = files.pop(0)
            total -= victim.stat().st_size
            victim.unlink(missing_ok=True)
            removed.append(victim.name)
        return removed

    def record_source_attempt(self, job_item_id: int, source: str, url: str,
                              http_status: int | None, code: str,
                              *, detail: str = "") -> int:
        """Persist one attempt with a sanitised URL (no credentials, ever).

        ``detail`` 是可选的一行人话补充（Wave 38A：``COOLDOWN_SKIPPED`` 要带上
        "还剩多少秒"）。它进 ``candidate_json`` 而不是新列——诊断面板读的是那个
        JSON，加一列会让所有既有读取方都要跟着改。
        """
        from ..acquisition.sources import sanitize_mapping, sanitize_url

        payload = sanitize_mapping({"url": sanitize_url(url), "code": code})
        if detail:
            payload["detail"] = str(detail)[:200]
        stamp = _now()
        with self.tx():
            cursor = self._conn.execute(
                "INSERT INTO source_attempts (job_item_id, source, candidate_json, http_status,"
                " error_type, elapsed_ms, attempted_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (job_item_id, source, json.dumps(payload, sort_keys=True), http_status,
                 None if code in ("CANDIDATES", "DOWNLOADED") else code, None, stamp))
        return int(cursor.lastrowid)

    def update_job_state(self, job_id: int, state: str, recovery_point: str | None = None,
                         *, stage: str | None = None) -> dict:
        """更新作业状态；``stage`` 只在显式传入时同步覆盖（旧调用零影响）。

        V2.1-T1：``jobs.stage`` 以前一直停在创建时的 ``QUEUED``，界面上看不出
        作业其实已经跑完。这里让状态与阶段一起前进，参数保持向后兼容。
        """
        if state not in ("PENDING", "RUNNING", "PAUSED", "DONE", "FAILED"):
            raise DatabaseError("E_JOB_STATE", state)
        with self.tx():
            if stage is None:
                cursor = self._conn.execute(
                    "UPDATE jobs SET state = ?, recovery_point = COALESCE(?, recovery_point),"
                    " updated_at = ? WHERE id = ?", (state, recovery_point, _now(), job_id))
            else:
                cursor = self._conn.execute(
                    "UPDATE jobs SET state = ?, stage = ?,"
                    " recovery_point = COALESCE(?, recovery_point), updated_at = ?"
                    " WHERE id = ?", (state, stage, recovery_point, _now(), job_id))
            if cursor.rowcount != 1:
                raise DatabaseError("E_JOB_MISSING", str(job_id))
        return {"job_id": job_id, "state": state, "stage": stage,
                "recovery_point": recovery_point}

    def list_job_items(self, job_id: int) -> list:
        rows = self._conn.execute(
            "SELECT id, doi_key, source, stage, state, attempts, error_code FROM job_items"
            " WHERE job_id = ? ORDER BY id", (job_id,)).fetchall()
        return [dict(row) for row in rows]

    def dismiss_job_items(self, job_id: int | None = None, *,
                          job_item_ids: list | None = None,
                          dois: list | None = None,
                          dismiss_all: bool = False,
                          allow_success_ids: list | set | tuple | None = None) -> dict:
        """把作业条目标记为 ``SKIPPED``——"这条我不要了"，不是"这条成功了"。

        V3.6 Wave 25。三个刻意的边界：

        * **只写 ``job_items``。** 不碰 ``works``、``work_files``，不碰磁盘上的
          任何文件。放弃一条下载条目不该让一篇已经入库的文献消失，也不该删掉
          用户硬盘上的 PDF。
        * **``SUCCESS`` 与 ``SKIPPED`` 都不可再改。** ``SUCCESS`` 是已经核验归档
          的事实，改它就等于伪造历史；``SKIPPED`` 幂等，重复调用不会把
          ``updated_at`` 一次次刷成新的。
        * **``error_code`` / ``stage`` 原样保留。** 它们是审计线索：为什么当初没
          拿到（``E_PAYWALL`` / ``E_CAPTCHA``）比"用户后来放弃了"更值得留档。
          新增的痕迹只有 ``state = 'SKIPPED'`` 与被推后的 ``updated_at``——零 schema
          迁移，``'SKIPPED'`` 本来就在 CHECK 约束里。

        匹配按 ``doi_key`` 大小写不敏感：调用方可能传 ``10.1038/NATURE14539``，
        也可能传中文文献的命名空间键（``fp:…`` / ``cstr:…`` / ``cnki:…``），
        两者都只是 ``job_items.doi_key`` 的一个值，无需分开处理。

        既不传 ``job_item_ids`` / ``dois`` 又没开 ``dismiss_all`` 时，**一条都不
        改**：一个空请求永远不该被解释成"全部放弃"。

        Wave 47A 新增 ``allow_success_ids``：白名单里的 ``SUCCESS`` 条目同样允许
        被置为 ``SKIPPED``。它只给"状态写着 SUCCESS、归档文件却已经不在盘上"的
        僵尸行用——判定由 ``collect_unresolved`` 做出，调用方把那些 ``job_item_id``
        传进来。默认 ``None`` 时行为与 Wave 25 完全一致：``SUCCESS`` 不可再改。
        """
        ids = []
        for value in (job_item_ids or []):
            try:
                ids.append(int(value))
            except (TypeError, ValueError):
                continue
        keys = []
        for value in (dois or []):
            text = str(value or "").strip()
            if text:
                keys.append(text.casefold())
        allowed_success: list = []
        seen_success: set = set()
        for value in (allow_success_ids or []):
            if isinstance(value, bool):
                continue
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number <= 0 or number in seen_success:
                continue
            seen_success.add(number)
            allowed_success.append(number)

        result = {"dismissed": 0, "job_id": job_id, "requested": len(ids) + len(keys),
                  "dismiss_all": bool(dismiss_all), "job_item_ids": []}
        if not ids and not keys and not dismiss_all:
            return result

        # ``LOWER(doi_key)`` on both sides: SQLite's ``LOWER`` only folds ASCII, and
        # every identifier we match on (DOI suffixes, ASCII namespaced keys) is
        # ASCII after the prefix, so this is exact for every real case and never
        # silently matches a different work.
        clauses, selector_params = [], []
        if ids:
            clauses.append("id IN (%s)" % ",".join("?" * len(ids)))
            selector_params.extend(ids)
        if keys:
            clauses.append("LOWER(doi_key) IN (%s)" % ",".join("?" * len(keys)))
            selector_params.extend(keys)
        selector = "(%s)" % " OR ".join(clauses) if clauses else "1 = 1"

        # 状态条件：默认 SUCCESS / SKIPPED 只读；只有白名单里被点名的 SUCCESS
        # 行（调用方已核对过归档文件确实不在盘上）才允许降级为 SKIPPED。
        if allowed_success:
            state_clause = (
                "(state NOT IN ('SUCCESS', 'SKIPPED')"
                " OR (state = 'SUCCESS' AND id IN (%s)))"
                % ",".join("?" * len(allowed_success)))
            state_params: list = list(allowed_success)
        else:
            state_clause = "state NOT IN ('SUCCESS', 'SKIPPED')"
            state_params = []

        where = state_clause + " AND " + selector
        params: list = state_params + selector_params
        if job_id is not None:
            where += " AND job_id = ?"
            params.append(int(job_id))
        sql = ("UPDATE job_items SET state = 'SKIPPED', updated_at = ? WHERE " + where)

        with self.tx():
            # Read the ids first: the GUI wants to know *which* rows changed so it
            # can drop exactly those lines instead of re-fetching everything.
            picked = [int(row["id"]) for row in self._conn.execute(
                "SELECT id FROM job_items WHERE " + where + " ORDER BY id", params).fetchall()]
            if not picked:
                return result
            cursor = self._conn.execute(sql, [_now()] + params)
            result["dismissed"] = int(cursor.rowcount or 0)
            result["job_item_ids"] = picked
        return result

    def get_latest_job_id(self, library_id: str | None = None) -> int | None:
        """最新一个作业的 id（可用 ``library_id`` 限定库）；没有任何作业返回 None。

        ``export --job latest`` 与 ``manual-import --job latest`` 共用这一条查询，
        避免两处各写一份"哪条算最新"的 SQL 而慢慢走偏。
        """
        if library_id:
            row = self._conn.execute(
                "SELECT id FROM jobs WHERE library_id = ? ORDER BY id DESC LIMIT 1",
                (library_id,)).fetchone()
        else:
            row = self._conn.execute(
                "SELECT id FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
        return int(row["id"]) if row is not None else None

    def list_unresolved_job_items(self, job_id: int | None = None, *,
                                  library_id: str | None = None) -> list:
        """作业条目 + 对应 ``works`` 元数据（只读，供导出与批量导入共用）。

        诚实的边界：SQLite 里没有"磁盘上确实存在这份 PDF"这一事实，所以这里**不替
        调用方下结论**。返回的是候选行（含 ``SUCCESS``），真正的"未完成"判定交给
        调用方按 ``_archived_path`` / 库根目录核对后完成——否则一个登记了 SUCCESS
        但文件被手工删掉的条目会被悄悄当成已完成，永远不再出现在清单里。

        ``works`` 用 DOI 左连接：Stage-2 只在主线程写过元数据行、没有 ``work_files``
        的条目照样能拿到 title/author/year，这正是浏览器兜底清单需要的信息。
        """
        sql = ("SELECT i.id AS job_item_id, i.job_id, i.doi_key AS doi, i.source,"
               " i.stage, i.state, i.error_code, j.library_id,"
               " w.id AS work_id, w.title, w.first_author_family, w.kind,"
               " w.isbn, w.edition, w.bib_json, w.abstract, w.language,"
               " w.fingerprint, w.external_ids_json"
               " FROM job_items i JOIN jobs j ON j.id = i.job_id"
               " LEFT JOIN works w ON (w.doi = lower(i.doi_key)"
               # Wave 15: a Chinese work has no DOI, so its job key is a
               # namespaced identifier (``fp:…``, ``cstr:…``, ``cnki:…``). Without
               # these arms the join returns NULL metadata and the export silently
               # loses the title the browser bridge needs.
               "  OR (i.doi_key LIKE 'fp:%' AND w.fingerprint = i.doi_key)"
               "  OR (i.doi_key LIKE 'cstr:%' AND json_valid(w.external_ids_json)"
               "      AND json_extract(w.external_ids_json, '$.cstr') = substr(i.doi_key, 6))"
               "  OR (i.doi_key LIKE 'cnki:%' AND json_valid(w.external_ids_json)"
               "      AND json_extract(w.external_ids_json, '$.cnki_id') = substr(i.doi_key, 6))"
               "  OR (i.doi_key LIKE 'wanfang:%' AND json_valid(w.external_ids_json)"
               "      AND json_extract(w.external_ids_json, '$.wanfang_id') = substr(i.doi_key, 9))"
               "  OR (i.doi_key LIKE 'vip:%' AND json_valid(w.external_ids_json)"
               "      AND json_extract(w.external_ids_json, '$.vip_id') = substr(i.doi_key, 5))"
               "  OR (i.doi_key LIKE 'ncpssd:%' AND json_valid(w.external_ids_json)"
               "      AND json_extract(w.external_ids_json, '$.ncpssd_id') = substr(i.doi_key, 8))"
               "  OR (i.doi_key LIKE 'pubscholar:%' AND json_valid(w.external_ids_json)"
               "      AND json_extract(w.external_ids_json, '$.pubscholar_id') = substr(i.doi_key, 12)))"
               " WHERE 1 = 1")
        params: list = []
        if job_id is not None:
            sql += " AND i.job_id = ?"
            params.append(job_id)
        if library_id:
            sql += " AND j.library_id = ?"
            params.append(library_id)
        sql += " ORDER BY i.job_id, i.id"
        return [dict(row) for row in self._conn.execute(sql, params).fetchall()]
