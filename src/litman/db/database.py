"""Authoritative product database (plan §5.2; D-TM-02 boundary).

Honest boundary — read this before trusting the file:
    * every write in this module goes through one API, one transaction at a time;
    * the threat model excludes a local attacker who can write the ``.sqlite3``
      bytes directly or run raw SQL. Such an attacker defeats any SQLite-backed
      design; we do not claim otherwise, and no log may say "C3 closed at the
      database level";
    * what is defended: our own bugs, mid-crash truncation, misclicks,
      multi-instance interference, and agent calls that skip the API.
"""

# P2 Wave 49A：实现已按职责拆到 db_helpers / db_works_mixin / db_jobs_mixin，
# 本模块保留为薄兼容门面：完整 re-export 原模块级符号，并组合 Database 类。
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from importlib import resources
from pathlib import Path
from .db_helpers import (  # noqa: F401
    DB_FILENAME,
    LOCK_FILENAME,
    STALE_LOCK_SECONDS,
    SCHEMA_VERSION,
    INDEX_GOVERNANCE_SQL,
    FTS_TABLE,
    _FTS_DDL_COLUMNS,
    _FTS_COLUMNS,
    _FTS_VALUES,
    _FTS_SELECT,
    FTS_SQL,
    FTS_REBUILD_SQL,
    FTS_UPSERT_SQL,
    CJK_FTS_TABLE,
    _CJK_FTS_DDL_COLUMNS,
    _CJK_FTS_COLUMNS,
    _CJK_FTS_EXTRA_VALUES,
    _CJK_FTS_EXTRA_SELECT,
    CJK_FTS_SQL,
    CJK_FTS_REBUILD_SQL,
    CJK_FTS_UPSERT_SQL,
    WORK_V4_COLUMNS,
    STRONG_EXTERNAL_KEYS,
    EXTERNAL_ID_NAMESPACES,
    WORK_KEY_PREFIXES,
    is_work_key,
    _FTS5_SUPPORTED,
    fts5_available,
    _TRIGRAM_SUPPORTED,
    fts5_trigram_available,
    compute_work_fingerprint,
    CORE_TABLES,
    NO_WAL_FILESYSTEMS,
    _VERIFIED_PATHS,
    _VERIFIED_GUARD,
    PID_REUSE_TOLERANCE_SECONDS,
    ITEM_STATES,
    TERMINAL_STATES,
    _ACTIVE_LOCK_PATHS,
    _ACTIVE_LOCK_GUARD,
    DatabaseError,
    _now,
    schema_sql,
    _volume_filesystem,
    _safe_journal_mode,
    _path_key,
    _path_signature,
    _remember_verified,
    _verified_signature,
    _forget_verified,
    _lock_key,
    _WIN32_API,
    _load_win32,
    _win32_probe,
    _posix_probe,
    _posix_start_time,
    _probe_process,
    _own_process_started_at,
    _merge_bib,
    _merge_external_ids,
    _find_work_by_external_ids,
    _nullctx,
)
from .db_jobs_mixin import _JobsMixin
from .db_works_mixin import _WorksMixin


class Database(_WorksMixin, _JobsMixin):
    """Single connection owner; create one per process, close on exit.

    ``verify`` controls how much integrity work an open pays for:

    * ``"auto"`` (default) — ``PRAGMA quick_check`` the first time this process
      sees a given database *state*, then a one-row ``sqlite_master`` read.
      The GUI opens the database once per HTTP request; a full check on every
      one of them was the single biggest source of latency on a 100 MB file.
    * ``"full"`` / ``True`` — always quick_check.
    * ``False`` — only the cheap header read (tests that inject a fixture).

    ``Database.integrity_check()`` still runs the full ``PRAGMA integrity_check``
    whenever the caller asks, so "fast open" never means "we stopped checking".
    """

    def __init__(self, portable_root: Path | str, *, lock: bool = True,
                 verify: str | bool = "auto") -> None:
        self.root = Path(portable_root).expanduser().resolve()
        self.path = self.root / "data" / DB_FILENAME
        self._lock_path = self.root / "data" / LOCK_FILENAME
        self._lock_key = _lock_key(self._lock_path)
        self._holds_lock = False
        self._verify_mode = verify
        self.recovered_stale_lock: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DatabaseError("E_DB_DIR", "cannot create %s" % self.path.parent) from exc
        self._lock = threading.RLock()
        self._healthy = False
        self.fts_available = False
        self.fts_cjk_available = False
        if lock:
            self._acquire_lock()
        try:
            self._conn = self._open()
            self._verify()
            self._apply_schema()
            # One catalog read, cached for the life of this connection: the
            # search path must not pay for it on every request.
            self.fts_available = self._fts_present()
            self.fts_cjk_available = self._cjk_fts_present()
            self._healthy = True
        except Exception:
            self.close()
            raise

    def _acquire_lock(self) -> None:
        for _ in range(2):
            with _ACTIVE_LOCK_GUARD:
                if self._lock_key in _ACTIVE_LOCK_PATHS:
                    raise DatabaseError(
                        "E_DB_LOCKED",
                        "this process already holds %s" % self._lock_path)
                try:
                    handle = os.open(str(self._lock_path),
                                     os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:
                    handle = None
            if handle is None:
                stale, reason = self._lock_staleness()
                if not stale:
                    raise DatabaseError("E_DB_LOCKED",
                                        "%s（%s）" % (self._lock_path, reason))
                try:
                    self._lock_path.unlink()
                except OSError as exc:
                    raise DatabaseError(
                        "E_DB_LOCKED",
                        "stale lock is not removable: %s（%s）" % (self._lock_path, reason)
                    ) from exc
                self.recovered_stale_lock = reason
                continue
            payload = json.dumps({
                "pid": os.getpid(),
                "process_started_at": _own_process_started_at(),
                "created_at": _now(),
                "exe": Path(sys.executable).name,
            }, ensure_ascii=False)
            try:
                with os.fdopen(handle, "w", encoding="utf-8") as stream:
                    stream.write(payload)
            except OSError as exc:
                raise DatabaseError("E_DB_LOCKED",
                                    "cannot write %s" % self._lock_path) from exc
            with _ACTIVE_LOCK_GUARD:
                _ACTIVE_LOCK_PATHS.add(self._lock_key)
            self._holds_lock = True
            return
        raise DatabaseError("E_DB_LOCKED", "could not acquire %s" % self._lock_path)

    def _read_lock_payload(self):
        """解析锁载荷；兼容老版本只写纯数字 PID 的格式。"""
        try:
            raw = self._lock_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            data = None
        if isinstance(data, dict):
            return data
        head = raw.splitlines()[0].strip()
        if head.isdigit():
            return {"pid": int(head), "process_started_at": None, "legacy": True}
        return None

    def _lock_staleness(self) -> tuple:
        """``(是否失效, 原因)``——「进程已退出」和「PID 被复用」都算失效。

        判不准的时候一律**不回收**：宁可让用户看到一个带 PID 的 E_DB_LOCKED，
        也不能抢走另一个仍在运行的实例的锁。
        """
        try:
            stat = self._lock_path.stat()
        except OSError:
            return False, "锁文件已消失"
        age = time.time() - stat.st_mtime
        payload = self._read_lock_payload()
        if payload is None:
            if age > STALE_LOCK_SECONDS:
                return True, "无法解析的锁已存在 %.1f 小时，按兜底规则回收" % (age / 3600.0)
            return False, "锁文件无法解析，且未超过 6 小时"
        pid = payload.get("pid")
        if not isinstance(pid, int) or pid <= 0:
            if age > STALE_LOCK_SECONDS:
                return True, "锁内没有可用的 PID，且已超过 6 小时"
            return False, "锁内没有可用的 PID"
        if pid == os.getpid():
            # 本进程没有把它记进活跃集合 → 上一轮没清干净的残留（进程内崩溃/测试预置）。
            return True, "锁由本进程遗留（PID %d），自动回收" % pid

        alive, started = _probe_process(pid)
        if alive is False:
            return True, "持有锁的进程 PID %d 已退出，自动回收" % pid
        if alive is True and started is not None:
            recorded = payload.get("process_started_at")
            if isinstance(recorded, (int, float)):
                drift = abs(started - float(recorded))
                if drift > PID_REUSE_TOLERANCE_SECONDS:
                    return True, ("PID %d 已被其它进程复用（启动时间相差 %.1f 秒），自动回收"
                                  % (pid, drift))
            elif payload.get("legacy") and started > stat.st_mtime + PID_REUSE_TOLERANCE_SECONDS:
                return True, ("PID %d 已被其它进程复用（进程比锁文件新 %.1f 秒），自动回收"
                              % (pid, started - stat.st_mtime))
        if alive is None and age > STALE_LOCK_SECONDS:
            return True, "无法判断持有进程是否存活，锁已超过 6 小时，按兜底规则回收"
        if alive is True:
            return False, "另一个 litman 实例正在运行（PID %d）" % pid
        return False, "锁被 PID %d 持有，无法确认其状态" % pid

    def _lock_is_stale(self) -> bool:
        return self._lock_staleness()[0]

    def _open(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=15.0,
                                   check_same_thread=False)
        except sqlite3.Error as exc:
            raise DatabaseError("E_DB_OPEN", str(exc)) from exc
        conn.row_factory = sqlite3.Row
        journal_mode = _safe_journal_mode(self.path)
        try:
            conn.execute("PRAGMA journal_mode = %s" % journal_mode)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA synchronous = NORMAL")
            # 16 MB page cache and in-memory temp tables: the works/browse
            # queries sort a few thousand rows and must not spill to a temp
            # file on the same removable drive.
            conn.execute("PRAGMA cache_size = -16000")
            conn.execute("PRAGMA temp_store = MEMORY")
        except sqlite3.Error as exc:
            conn.close()
            # A file that is not a database at all fails on the very first
            # PRAGMA; reporting that as E_DB_PRAGMA would send the user looking
            # for a configuration problem instead of a damaged file.
            message = str(exc).casefold()
            if "not a database" in message or "malformed" in message:
                raise DatabaseError("E_DB_CORRUPT", str(exc)) from exc
            raise DatabaseError("E_DB_PRAGMA", str(exc)) from exc
        return conn

    def _verify(self) -> None:
        mode = self._verify_mode
        if mode is True or (isinstance(mode, str) and mode.strip().casefold() == "full"):
            self._quick_check()
            return
        if mode is False:
            self._header_read()
            return
        cached = _verified_signature(self.path)
        if cached is not None and cached == _path_signature(self.path):
            self._header_read()
        else:
            self._quick_check()

    def _header_read(self) -> None:
        """Cheap "is this even a database" probe — one row from the catalog."""
        try:
            self._conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.DatabaseError as exc:
            _forget_verified(self.path)
            raise DatabaseError("E_DB_CORRUPT", str(exc)) from exc

    def _quick_check(self) -> None:
        try:
            row = self._conn.execute("PRAGMA quick_check").fetchone()
        except sqlite3.DatabaseError as exc:
            _forget_verified(self.path)
            raise DatabaseError("E_DB_CORRUPT", str(exc)) from exc
        if row is None or row[0] != "ok":
            _forget_verified(self.path)
            raise DatabaseError("E_DB_CORRUPT",
                                "quick_check reported %r" % (row[0] if row else None,))

    def _schema_is_current(self) -> bool:
        version = self._user_version()
        if version < SCHEMA_VERSION:
            return False
        try:
            names = {str(item[0]) for item in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
        except sqlite3.DatabaseError:
            return False
        if not CORE_TABLES.issubset(names):
            return False
        # A v3 store owns an FTS index. On a SQLite built without FTS5 the
        # contract is "LIKE search, no index" and this stays True — otherwise
        # every open would re-run the migration and re-copy the database.
        if fts5_available() and FTS_TABLE not in names:
            return False
        if fts5_trigram_available() and CJK_FTS_TABLE not in names:
            return False
        return True

    def _user_version(self) -> int:
        try:
            row = self._conn.execute("PRAGMA user_version").fetchone()
        except sqlite3.Error:
            return 0
        try:
            return int(row[0]) if row is not None else 0
        except (TypeError, ValueError):
            return 0

    def _fts_present(self) -> bool:
        try:
            row = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (FTS_TABLE,)).fetchone()
        except sqlite3.Error:
            return False
        return row is not None

    def _cjk_fts_present(self) -> bool:
        try:
            row = self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                (CJK_FTS_TABLE,)).fetchone()
        except sqlite3.Error:
            return False
        return row is not None

    def _backup_before_v3(self) -> Path | None:
        """Back-compat alias for the v3-era name; the target is now v4."""
        return self._backup_before_migration(SCHEMA_VERSION)

    def _backup_before_migration(self, target_version: int) -> Path | None:
        """Copy the pre-migration database once, before any DDL touches it.

        ``backups/pre-v<target>-<UTC stamp>.sqlite3``: two runs in the same
        second keep the first copy (the second would be a *post*-migration file,
        which is worse than useless under that name). A WAL checkpoint first, so
        the copy contains every committed page rather than a stale main file.
        """
        try:
            if not self.path.is_file() or self.path.stat().st_size <= 0:
                return None
        except OSError:
            return None
        directory = self.root / "backups"
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise DatabaseError("E_DB_BACKUP", "cannot create %s" % directory) from exc
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = directory / ("pre-v%d-%s.sqlite3" % (int(target_version), stamp))
        if target.exists():
            return target
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass  # a DELETE-journal database simply has nothing to checkpoint
        try:
            shutil.copy2(self.path, target)
        except OSError as exc:
            raise DatabaseError("E_DB_BACKUP", "cannot copy %s" % self.path.name) from exc
        return target

    def _ensure_mtime_column(self) -> None:
        try:
            columns = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(files)")}
        except sqlite3.Error:
            return
        if columns and "mtime_ns" not in columns:
            self._conn.execute("ALTER TABLE files ADD COLUMN mtime_ns INTEGER")

    def _ensure_work_columns(self) -> None:
        """Add the four v4 identity/metadata columns to an existing ``works``.

        Idempotent: the check reads ``PRAGMA table_info`` first, so a fresh store
        (which got them from ``schema_v1.sql``) pays two catalog reads and no DDL.
        """
        try:
            columns = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(works)")}
        except sqlite3.Error:
            return
        if not columns:
            return
        for name, definition in WORK_V4_COLUMNS:
            if name in columns:
                continue
            self._conn.execute("ALTER TABLE works ADD COLUMN %s %s" % (name, definition))
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_works_fingerprint ON works(fingerprint)")

    def _ensure_fts(self, *, rebuild: bool) -> None:
        if not fts5_available():
            return
        try:
            self._conn.executescript(FTS_SQL)
            if fts5_trigram_available():
                self._conn.executescript(CJK_FTS_SQL)
        except sqlite3.OperationalError as exc:
            # Only "this build has no FTS5 / no trigram" is survivable — search
            # then runs on the LIKE path. Anything else is a real DDL bug and
            # must not leave a silently unsynchronised index behind.
            if "fts5" not in str(exc).casefold() and "trigram" not in str(exc).casefold():
                raise
            return
        if rebuild:
            self.rebuild_fts()
        self.fts_available = True
        self.fts_cjk_available = self._cjk_fts_present()

    def _apply_index_governance(self) -> None:
        """v5 索引治理：补 3 个缺失的、删 2 个已被唯一约束/复合索引覆盖的。

        幂等：新建库跑完 ``schema_v1.sql`` 时这些语句是空操作，v4 旧库则在这里
        真正完成迁移。冗余索引不是"多花一点空间"——每次写 ``files`` 都要多维护
        一条与唯一约束完全同键的 b-tree。
        """
        for statement in INDEX_GOVERNANCE_SQL:
            self._conn.execute(statement)

    def _apply_schema(self) -> None:
        """Run the DDL once per database, then record ``PRAGMA user_version``.

        Re-executing 160 lines of ``CREATE ... IF NOT EXISTS`` on every request
        was pure overhead: ``user_version`` plus a catalog check answers the
        same question with two reads.

        For a populated store below the current version this is a *migration*,
        so it backs the file up first and only then adds the columns / indexes.
        A fresh or empty database skips the backup: there is nothing to lose.
        """
        try:
            if self._schema_is_current():
                return
            previous = self._user_version()
            rebuild = previous < SCHEMA_VERSION or not self._fts_present()
            if previous < SCHEMA_VERSION:
                self._backup_before_migration(SCHEMA_VERSION)
            # 列要在跑 DDL 之前补：``schema_v1.sql`` 里有
            # ``CREATE INDEX ... ON works(fingerprint)``，对一个 v2/v3 的旧库
            # 来说那条语句会在"列还不存在"时直接炸掉。新建库时这张表还不存在，
            # ``_ensure_work_columns`` 只看得到空 catalog，会立刻返回。
            self._ensure_work_columns()
            self._conn.executescript(schema_sql())
            self._apply_index_governance()
            self._ensure_mtime_column()
            self._ensure_fts(rebuild=rebuild)
            self._conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
        except DatabaseError:
            raise
        except sqlite3.Error as exc:
            raise DatabaseError("E_DB_SCHEMA", str(exc)) from exc

    def close(self) -> None:
        conn = getattr(self, "_conn", None)
        if conn is not None:
            try:
                conn.close()
            finally:
                self._conn = None
        # Record the signature only now: closing checkpoints the WAL, so this is
        # the first moment the on-disk bytes are final. A failed open never gets
        # here with ``_healthy`` set, so a damaged file is never cached as good.
        if self._healthy:
            self._healthy = False
            _remember_verified(self.path)
        if self._holds_lock:
            try:
                self._lock_path.unlink()
            except OSError:
                pass
            self._holds_lock = False
        with _ACTIVE_LOCK_GUARD:
            _ACTIVE_LOCK_PATHS.discard(self._lock_key)

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    @contextmanager
    def tx(self):
        """BEGIN IMMEDIATE ... COMMIT; any exception rolls the whole block back."""
        with self._lock:
            if self._conn.in_transaction:
                raise DatabaseError("E_DB_NESTED_TX", "caller is already inside a transaction")
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            else:
                if self._conn.in_transaction:
                    self._conn.execute("COMMIT")

    def integrity_check(self) -> str:
        """Full ``PRAGMA integrity_check`` — always run when asked, never cached.

        ``verify="auto"`` only skips the *quick* check on reopen; a caller that
        wants the expensive, page-by-page verdict still gets it here.
        """
        try:
            row = self._conn.execute("PRAGMA integrity_check").fetchone()
        except sqlite3.DatabaseError as exc:
            _forget_verified(self.path)
            raise DatabaseError("E_DB_CORRUPT", str(exc)) from exc
        return str(row[0]) if row is not None else "unknown"

    def integrity_report(self) -> dict:
        row_value = self.integrity_check()
        tables = [r[0] for r in self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()]
        return {"integrity": row_value, "tables": tables,
                "tables_count": len([t for t in tables if not t.startswith("sqlite_")])}
