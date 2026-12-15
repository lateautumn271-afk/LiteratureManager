"""Works / files / FTS5 / library-browse mixin for :class:`litman.db.Database`.

P2 Wave 49A 自 ``database.py`` 拆出；方法体保持原实现逐字不变。
"""

from __future__ import annotations

import json
import sqlite3

from .db_helpers import (
    CJK_FTS_REBUILD_SQL,
    CJK_FTS_UPSERT_SQL,
    DatabaseError,
    FTS_REBUILD_SQL,
    FTS_UPSERT_SQL,
    compute_work_fingerprint,
)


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



class _WorksMixin:
    def register_library(self, library_id: str, name: str, root_path: str) -> dict:
        if not library_id or not name:
            raise DatabaseError("E_LIBRARY_ARG", "library_id and name are required")
        stamp = _now()
        with self.tx():
            try:
                self._conn.execute(
                    "INSERT INTO libraries (id, name, root_path, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?)", (library_id, name, str(root_path), stamp, stamp))
            except sqlite3.IntegrityError as exc:
                raise DatabaseError("E_LIBRARY_DUPLICATE", str(exc)) from exc
        return {"id": library_id, "name": name, "root_path": str(root_path)}

    def list_libraries(self) -> list:
        rows = self._conn.execute(
            "SELECT id, name, root_path, relocatable FROM libraries ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def relocate_library(self, library_id: str, new_root: str) -> dict:
        """Re-bind the root only; every stored file path is relative (A-28)."""
        with self.tx():
            cursor = self._conn.execute(
                "UPDATE libraries SET root_path = ?, updated_at = ? WHERE id = ?",
                (str(new_root), _now(), library_id))
            if cursor.rowcount != 1:
                raise DatabaseError("E_LIBRARY_MISSING", library_id)
        return {"id": library_id, "root_path": str(new_root)}

    def get_library(self, library_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT id, name, root_path, relocatable FROM libraries WHERE id = ?",
            (library_id,)).fetchone()
        return dict(row) if row else None

    def sync_work_fts(self, work_id: int) -> bool:
        """Re-index exactly one work in **both** indexes (the trigger body, in Python).

        Triggers already cover every write, so this exists for repairs and for
        callers that built a work row through a path SQLite cannot see (a test
        fixture writing a JSON snapshot, for instance).
        """
        if not self._fts_present():
            return False
        with self.tx():
            self._conn.execute("DELETE FROM works_fts WHERE rowid = ?", (int(work_id),))
            self._conn.execute(FTS_UPSERT_SQL, (int(work_id),))
            if self._cjk_fts_present():
                self._conn.execute("DELETE FROM works_fts_cjk WHERE rowid = ?", (int(work_id),))
                self._conn.execute(CJK_FTS_UPSERT_SQL, (int(work_id),))
        return True

    def rebuild_fts(self) -> int:
        """Drop and repopulate both indexes from ``works``; returns rows indexed."""
        if not self._fts_present():
            return 0
        with self.tx():
            self._conn.execute("DELETE FROM works_fts")
            self._conn.execute(FTS_REBUILD_SQL)
            if self._cjk_fts_present():
                self._conn.execute("DELETE FROM works_fts_cjk")
                self._conn.execute(CJK_FTS_REBUILD_SQL)
            row = self._conn.execute("SELECT COUNT(*) AS n FROM works_fts").fetchone()
        return int(row["n"] or 0) if row is not None else 0

    def get_validation_cache(self, sha256: str, validator_version: str) -> dict | None:
        row = self._conn.execute(
            "SELECT status, page_count, has_text_layer, is_image_scan, anomalies_json,"
            " metadata_json, text_sample FROM validation_cache"
            " WHERE sha256 = ? AND validator_version = ?", (sha256, validator_version)).fetchone()
        if row is None:
            return None
        return {"status": row["status"], "page_count": row["page_count"],
                "has_text_layer": row["has_text_layer"], "is_image_scan": row["is_image_scan"],
                "anomalies": json.loads(row["anomalies_json"]),
                "metadata": json.loads(row["metadata_json"]),
                "text_sample": row["text_sample"]}

    def put_validation_cache(self, *, sha256: str, validator_version: str, status: str,
                             page_count: int, has_text_layer: bool, is_image_scan: bool,
                             anomalies, metadata, text_sample: str) -> None:
        with self.tx():
            self._conn.execute(
                "INSERT OR REPLACE INTO validation_cache (sha256, validator_version, status,"
                " page_count, has_text_layer, is_image_scan, anomalies_json, metadata_json,"
                " text_sample, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (sha256, validator_version, status, int(page_count), int(bool(has_text_layer)),
                 int(bool(is_image_scan)), json.dumps(list(anomalies or [])),
                 json.dumps(dict(metadata or {}), sort_keys=True), text_sample or "", _now()))

    def record_identity_evidence(self, work_id, method: str, evidence) -> int:
        if method not in ("MATCHED_BY_DOI", "MATCHED_BY_COMPOSITE_EVIDENCE",
                          "CONFLICT", "INSUFFICIENT_EVIDENCE"):
            raise DatabaseError("E_IDENTITY_METHOD", method)
        with self.tx():
            cursor = self._conn.execute(
                "INSERT INTO identity_evidence (work_id, method, evidence_json, created_at)"
                " VALUES (?, ?, ?, ?)",
                (work_id, method, json.dumps(evidence or {}, sort_keys=True, default=str), _now()))
        return int(cursor.lastrowid)

    def list_identity_evidence(self, work_id=None) -> list:
        if work_id is None:
            rows = self._conn.execute(
                "SELECT id, work_id, method, evidence_json, created_at FROM identity_evidence"
                " ORDER BY id").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT id, work_id, method, evidence_json, created_at FROM identity_evidence"
                " WHERE work_id = ? ORDER BY id", (work_id,)).fetchall()
        return [{"id": row["id"], "work_id": row["work_id"], "method": row["method"],
                 "evidence": json.loads(row["evidence_json"]), "created_at": row["created_at"]}
                for row in rows]

    def remove_library_works(self, library_id: str, work_ids: list) -> dict:
        """把若干文献记录从某个库的索引里摘掉——只动数据库，绝不碰磁盘。

        Wave 47A。「从文献库移除」是索引维护动作，不是文件操作：

        * 只摘掉本库的 ``work_files`` 关联，以及本库不再被任何关联引用的
          ``files`` 行；磁盘上的 PDF、目录与 mtime 一个字节都不改，返回值里的
          ``disk_touched`` 恒为 ``False``。
        * 只有**全库**都不再有任何 ``work_files`` 引用的 ``works`` 行才被清掉；
          同一个 ``work_id`` 若还被另一个库挂着，那边原样保留。
        * ``identity_evidence`` 显式按 ``work_id`` 清，不依赖连接上的
          ``PRAGMA foreign_keys`` 是否打开。
        * ``works`` 的 FTS5 触发器会同步清掉 ``works_fts`` / ``works_fts_cjk``，
          检索不会再命中已清掉的孤儿文献。
        """
        if self.get_library(library_id) is None:
            raise DatabaseError("E_LIBRARY_MISSING", library_id)

        wanted: list = []
        seen: set = set()
        for value in (work_ids or []):
            if isinstance(value, bool):
                continue
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number <= 0 or number in seen:
                continue
            seen.add(number)
            wanted.append(number)

        result = {
            "library_id": library_id,
            "unlinked": 0,
            "removed_files": 0,
            "removed_works": 0,
            "removed_work_ids": [],
            "deleted_orphan_work_ids": [],
            "missing_work_ids": [],
            "disk_touched": False,
        }
        if not wanted:
            return result

        marks = ",".join("?" * len(wanted))
        with self.tx() as conn:
            links = conn.execute(
                "SELECT work_id, file_id FROM work_files"
                " WHERE library_id = ? AND work_id IN (%s)" % marks,
                [library_id] + wanted).fetchall()
            linked_works = sorted({int(row["work_id"]) for row in links})
            linked_files = sorted({int(row["file_id"]) for row in links})
            result["removed_work_ids"] = linked_works
            result["missing_work_ids"] = [wid for wid in wanted
                                          if wid not in set(linked_works)]
            if not links:
                return result

            cursor = conn.execute(
                "DELETE FROM work_files WHERE library_id = ? AND work_id IN (%s)" % marks,
                [library_id] + wanted)
            result["unlinked"] = int(cursor.rowcount or 0)

            dropped_files = 0
            for file_id in linked_files:
                still = conn.execute(
                    "SELECT COUNT(*) AS n FROM work_files WHERE file_id = ?",
                    (file_id,)).fetchone()["n"]
                if still:
                    continue
                cursor = conn.execute(
                    "DELETE FROM files WHERE id = ? AND library_id = ?",
                    (file_id, library_id))
                dropped_files += int(cursor.rowcount or 0)
            result["removed_files"] = dropped_files

            orphans = []
            for work_id in linked_works:
                remaining = conn.execute(
                    "SELECT COUNT(*) AS n FROM work_files WHERE work_id = ?",
                    (work_id,)).fetchone()["n"]
                if not remaining:
                    orphans.append(work_id)
            if orphans:
                orphan_marks = ",".join("?" * len(orphans))
                conn.execute(
                    "DELETE FROM identity_evidence WHERE work_id IN (%s)" % orphan_marks,
                    orphans)
                cursor = conn.execute(
                    "DELETE FROM works WHERE id IN (%s)" % orphan_marks, orphans)
                result["removed_works"] = int(cursor.rowcount or 0)
                result["deleted_orphan_work_ids"] = orphans
        return result

    def upsert_work(self, *, doi=None, kind="ARTICLE", title=None, first_author_family=None,
                    isbn=None, edition=None, year=None, bib=None, conn=None,
                    external_ids=None, abstract=None, language=None,
                    fingerprint=None) -> int:
        """One works row per identity; extra copies live in work_files.

        ``bib`` carries structured bibliographic fields plus upstream provenance
        (``authors`` / ``journal`` / ``volume`` / ``pages`` / ``decided_by`` /
        ``discovery_source`` / ``tier`` / ``metadata_source``). On an existing row
        it is *merged*, never replaced wholesale: a later partial update (e.g. a
        re-download that only knows the DOI) must not erase the provenance the
        first pass recorded. Empty values never overwrite non-empty ones, and an
        existing non-empty ``isbn`` is never clobbered.

        Identity order (Wave 15), first hit wins:

        1. a normalised DOI — the pre-existing behaviour, unchanged;
        2. a strong external id (CSTR → CNKI → Wanfang → VIP) for a work that has
           no DOI;
        3. the deterministic ``fingerprint`` over title + first author + year,
           again only for a DOI-less row.

        Step 3 is what stops a repeated Chinese import from creating a second
        ``works`` row every time the same PDF is scanned in.
        """
        normalised = (doi or "").strip().lower() or None
        stamp = _now()
        incoming_bib = dict(bib or {})
        incoming_ids = {str(key).strip(): str(value).strip()
                        for key, value in dict(external_ids or {}).items()
                        if str(key or "").strip() and str(value or "").strip()}
        computed_fp = str(fingerprint or "").strip() or compute_work_fingerprint(
            title=title, first_author_family=first_author_family, year=year)
        own = conn is None
        ctx = self.tx() if own else _nullctx(conn)
        with ctx as active:
            row = None
            if normalised:
                row = active.execute(
                    "SELECT id, isbn, bib_json, external_ids_json, abstract, language,"
                    " fingerprint FROM works WHERE doi = ?", (normalised,)).fetchone()
            elif incoming_ids:
                row = _find_work_by_external_ids(active, incoming_ids)
            if row is None and computed_fp and not normalised:
                row = active.execute(
                    "SELECT id, isbn, bib_json, external_ids_json, abstract, language,"
                    " fingerprint FROM works WHERE fingerprint = ? AND doi IS NULL"
                    " LIMIT 1", (computed_fp,)).fetchone()
            if row is not None:
                merged = _merge_bib(row["bib_json"], year, incoming_bib)
                merged_ids = _merge_external_ids(row["external_ids_json"], incoming_ids)
                active.execute(
                    "UPDATE works SET title = COALESCE(?, title),"
                    " first_author_family = COALESCE(?, first_author_family),"
                    " kind = ?, edition = COALESCE(?, edition),"
                    " isbn = COALESCE(NULLIF(isbn, ''), ?), bib_json = ?,"
                    " external_ids_json = ?,"
                    " abstract = COALESCE(NULLIF(abstract, ''), NULLIF(?, '')),"
                    " language = COALESCE(NULLIF(language, ''), NULLIF(?, '')),"
                    " fingerprint = COALESCE(fingerprint, ?), updated_at = ?"
                    " WHERE id = ?",
                    (title, first_author_family, kind, edition, isbn, merged,
                     merged_ids, str(abstract or "").strip(), str(language or "").strip(),
                     computed_fp, stamp, row["id"]))
                return int(row["id"])
            bib_json = _merge_bib(None, year, incoming_bib)
            try:
                cursor = active.execute(
                    "INSERT INTO works (doi, isbn, kind, edition, title, first_author_family,"
                    " bib_json, external_ids_json, abstract, language, fingerprint,"
                    " created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (normalised, isbn, kind, edition, title, first_author_family,
                     bib_json, _merge_external_ids(None, incoming_ids),
                     str(abstract or "").strip() or None,
                     str(language or "").strip() or None,
                     computed_fp, stamp, stamp))
            except sqlite3.IntegrityError as exc:
                raise DatabaseError("E_WORK_DUPLICATE", str(exc)) from exc
        return int(cursor.lastrowid)

    def get_work_by_doi(self, doi: str) -> dict | None:
        normalised = (doi or "").strip().lower()
        if not normalised:
            return None
        row = self._conn.execute("SELECT * FROM works WHERE doi = ?", (normalised,)).fetchone()
        return dict(row) if row else None

    def get_work_by_key(self, key: str) -> dict | None:
        """Resolve a work by DOI, ``fp:`` fingerprint, or ``cstr:``/``cnki:``/…

        ``job_items.doi_key`` is NOT NULL but a Chinese work may have no DOI at
        all, so the key column carries a namespaced identifier instead. This is
        the one reader that understands every shape, which keeps
        ``get_work_by_doi`` honest (it still answers only for real DOIs).
        """
        text = str(key or "").strip()
        if not text:
            return None
        lowered = text.casefold()
        row = None
        if lowered.startswith("fp:"):
            row = self._conn.execute(
                "SELECT * FROM works WHERE fingerprint = ? LIMIT 1", (text,)).fetchone()
        elif lowered.startswith(("cstr:", "cnki:", "wanfang:", "vip:",
                                 "ncpssd:", "pubscholar:")):
            prefix, _, value = text.partition(":")
            field = {"cstr": "cstr", "cnki": "cnki_id", "wanfang": "wanfang_id",
                     "vip": "vip_id", "ncpssd": "ncpssd_id",
                     "pubscholar": "pubscholar_id"}.get(prefix.casefold())
            if field and value.strip():
                row = self._conn.execute(
                    "SELECT * FROM works WHERE json_valid(external_ids_json)"
                    " AND json_extract(external_ids_json, ?) = ? LIMIT 1",
                    ("$." + field, value.strip())).fetchone()
        else:
            row = self._conn.execute("SELECT * FROM works WHERE doi = ?",
                                     (lowered,)).fetchone()
        return dict(row) if row else None

    def upsert_file(self, *, library_id: str, rel_path: str, size_bytes: int, sha256: str,
                    mtime_ns: int | None = None, tech_state: str = "OK",
                    validator_version: str | None = None, conn=None) -> int:
        stamp = _now()
        own = conn is None
        ctx = self.tx() if own else _nullctx(conn)
        with ctx as active:
            row = active.execute(
                "SELECT id FROM files WHERE library_id = ? AND rel_path = ?",
                (library_id, rel_path)).fetchone()
            if row is not None:
                active.execute(
                    "UPDATE files SET size_bytes = ?, sha256 = ?, mtime_ns = ?, tech_state = ?,"
                    " validator_version = ?, validated_at = ? WHERE id = ?",
                    (int(size_bytes), sha256, mtime_ns, tech_state, validator_version, stamp,
                     row["id"]))
                return int(row["id"])
            cursor = active.execute(
                "INSERT INTO files (library_id, rel_path, size_bytes, mtime_ns, sha256,"
                " tech_state, validator_version, validated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (library_id, rel_path, int(size_bytes), mtime_ns, sha256, tech_state,
                 validator_version, stamp))
        return int(cursor.lastrowid)

    def link_work_file(self, work_id: int, file_id: int, library_id: str, *,
                       is_primary: bool = False, status: str = "LINKED", conn=None) -> int:
        own = conn is None
        ctx = self.tx() if own else _nullctx(conn)
        with ctx as active:
            row = active.execute(
                "SELECT id FROM work_files WHERE work_id = ? AND file_id = ?",
                (work_id, file_id)).fetchone()
            if row is not None:
                return int(row["id"])
            cursor = active.execute(
                "INSERT INTO work_files (work_id, file_id, library_id, is_primary, status)"
                " VALUES (?, ?, ?, ?, ?)",
                (work_id, file_id, library_id, int(bool(is_primary)), status))
        return int(cursor.lastrowid)

    def list_work_files(self, work_id=None, library_id=None) -> list:
        sql = ("SELECT wf.id, wf.work_id, wf.file_id, wf.library_id, wf.is_primary, wf.status,"
               " f.rel_path, f.sha256, f.size_bytes, f.tech_state, f.validator_version, w.doi"
               " FROM work_files wf JOIN files f ON f.id = wf.file_id"
               " LEFT JOIN works w ON w.id = wf.work_id WHERE 1 = 1")
        params = []
        if work_id is not None:
            sql += " AND wf.work_id = ?"
            params.append(work_id)
        if library_id is not None:
            sql += " AND wf.library_id = ?"
            params.append(library_id)
        sql += " ORDER BY wf.id"
        return [dict(row) for row in self._conn.execute(sql, params).fetchall()]

    def list_library_files(self, library_id: str) -> list:
        """Every file of one library with its work's bibliography, in **one** query.

        ``plan_organize()`` used to call ``get_work_by_doi()`` once per candidate;
        on a 15k library that is 15k round-trips through ``sqlite3`` (and 15k
        ``json.loads`` of the same ``bib_json``). The join below answers the whole
        question at once, and it is driven by ``files`` so a file with no work
        link still comes back (with ``NULL`` bibliography) instead of vanishing.

        One row per file: when a file is linked to more than one work the primary
        link wins (``ORDER BY wf.is_primary DESC``) and the rest are dropped by
        ``setdefault`` in the caller's dict — the plan only ever needs one name.
        """
        rows = self._conn.execute(
            "SELECT f.rel_path, f.size_bytes, f.mtime_ns, f.sha256, f.tech_state,"
            " wf.work_id, w.doi, w.title, w.first_author_family, w.kind, w.bib_json"
            " FROM files f"
            " LEFT JOIN work_files wf ON wf.file_id = f.id AND wf.library_id = f.library_id"
            " LEFT JOIN works w ON w.id = wf.work_id"
            " WHERE f.library_id = ?"
            " ORDER BY f.rel_path, wf.is_primary DESC, wf.id", (library_id,)).fetchall()
        return [dict(row) for row in rows]

    def find_verified_work_in_other_libraries(self, doi: str, exclude_library_id: str) -> list:
        normalised = (doi or "").strip().lower()
        rows = self._conn.execute(
            "SELECT wf.library_id, wf.work_id, f.rel_path, f.sha256, f.tech_state FROM work_files wf"
            " JOIN files f ON f.id = wf.file_id JOIN works w ON w.id = wf.work_id"
            " WHERE w.doi = ? AND wf.library_id != ?", (normalised, exclude_library_id)).fetchall()
        return [dict(row) for row in rows]

    def move_file_record(self, library_id: str, old_rel: str, new_rel: str, *,
                         conn=None) -> bool:
        """Keep files.rel_path in step with a completed on-disk move.

        ``conn`` lets ``apply_plan`` fold the rel_path updates of a whole batch
        into one transaction: on exFAT every ``COMMIT`` is an fsync, and 1,248
        moves used to cost 3,700+ of them.
        """
        if old_rel == new_rel:
            return False
        own = conn is None
        ctx = self.tx() if own else _nullctx(conn)
        with ctx as active:
            row = active.execute(
                "SELECT id FROM files WHERE library_id = ? AND rel_path = ?",
                (library_id, old_rel)).fetchone()
            if row is None:
                return False
            active.execute("UPDATE files SET rel_path = ? WHERE id = ?", (new_rel, row["id"]))
        return True

    def move_file_to_library(self, file_id: int, library_id: str, rel_path: str,
                             *, conn=None) -> bool:
        """把一条 ``files`` 记录整体搬到另一个库（跨库迁移的唯一写入口）。

        ``library_id`` 与 ``rel_path`` 必须一起改：``files`` 上有
        ``UNIQUE(library_id, rel_path)``，分两步改会在中间态撞唯一约束。
        冲突（``IntegrityError``）故意让它抛出去——那是计划阶段的避碰没算干净，
        执行阶段应当整批回滚，而不是猜一个"差不多"的名字顶上。
        """
        own = conn is None
        ctx = self.tx() if own else _nullctx(conn)
        with ctx as active:
            row = active.execute(
                "SELECT id FROM files WHERE id = ?", (int(file_id),)).fetchone()
            if row is None:
                return False
            active.execute(
                "UPDATE files SET library_id = ?, rel_path = ? WHERE id = ?",
                (library_id, rel_path, int(file_id)))
        return True

    def delete_file_record(self, library_id: str, rel_path: str, *, conn=None) -> None:
        own = conn is None
        ctx = self.tx() if own else _nullctx(conn)
        with ctx as active:
            row = active.execute(
                "SELECT id FROM files WHERE library_id = ? AND rel_path = ?",
                (library_id, rel_path)).fetchone()
            if row is None:
                return
            active.execute("DELETE FROM work_files WHERE file_id = ?", (row["id"],))
            active.execute("DELETE FROM files WHERE id = ?", (row["id"],))
