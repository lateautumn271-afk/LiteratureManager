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

DB_FILENAME = "litman.sqlite3"
LOCK_FILENAME = ".litman.lock"
STALE_LOCK_SECONDS = 6 * 3600

#: Schema generation owned by this build. ``PRAGMA user_version`` below this
#: value means "run schema_v1.sql once"; at or above it means "the DDL already
#: happened", which is what keeps a per-request open from re-executing the whole
#: script on every HTTP call.
#:
#: v3 (Wave 11) adds two things that are *migrations*, not just DDL:
#:   * ``files.mtime_ns`` — an ALTER on databases created before the column
#:     existed (the schema file has carried it since v2, but old files did not);
#:   * ``works_fts`` — one FTS5 row per work, kept in sync by triggers so even
#:     raw SQL paths (adoption, migration, enrichment) cannot desynchronise it.
#:
#: v4 (Wave 15) makes Chinese literature first class:
#:   * four nullable/defaulted ``works`` columns — ``fingerprint`` (identity for
#:     works that have no DOI at all), ``external_ids_json`` (CSTR / CNKI / Wanfang
#:     / VIP ids), ``abstract`` and ``language``;
#:   * ``works_fts_cjk`` — a second FTS5 index with the ``trigram`` tokenizer, the
#:     only tokenizer that can match *inside* a Chinese phrase. English keeps
#:     ``works_fts`` (``unicode61``) untouched.
SCHEMA_VERSION = 5

#: v5 索引治理（幂等）。三条补缺：attempts 按条目、证据按 works、作业按库+状态；
#: 两条清理：``files(library_id, rel_path)`` 已有 UNIQUE 约束自带索引，
#: ``work_files(library_id)`` 被 ``(library_id, work_id)`` 的最左前缀覆盖。
INDEX_GOVERNANCE_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_source_attempts_job_item"
    " ON source_attempts(job_item_id)",
    "CREATE INDEX IF NOT EXISTS idx_identity_evidence_work"
    " ON identity_evidence(work_id)",
    "CREATE INDEX IF NOT EXISTS idx_jobs_library_state ON jobs(library_id, state)",
    "DROP INDEX IF EXISTS idx_files_lib_rel",
    "DROP INDEX IF EXISTS idx_work_files_library",
)


#: The FTS index row for a work: doi / title / first author / authors / journal /
#: year / every linked rel_path. ``work_id`` is UNINDEXED because it is metadata,
#: and the rowid is the work id so a resync is one ``INSERT OR REPLACE``.
FTS_TABLE = "works_fts"

_FTS_DDL_COLUMNS = ("work_id UNINDEXED, doi, title, first_author_family, authors,"
                    " journal, year, rel_paths")
_FTS_COLUMNS = ("work_id, doi, title, first_author_family, authors,"
                " journal, year, rel_paths")

_FTS_VALUES = (
    "new.id, new.id, new.doi, new.title, new.first_author_family,"
    " CASE WHEN json_valid(new.bib_json)"
    "      THEN json_extract(new.bib_json, '$.authors') END,"
    " CASE WHEN json_valid(new.bib_json)"
    "      THEN json_extract(new.bib_json, '$.journal') END,"
    " CASE WHEN json_valid(new.bib_json)"
    "      THEN CAST(json_extract(new.bib_json, '$.year') AS TEXT) END,"
    " (SELECT group_concat(f.rel_path, ' ') FROM work_files wf"
    "  JOIN files f ON f.id = wf.file_id WHERE wf.work_id = new.id)")

_FTS_SELECT = (
    "w.id, w.id, w.doi, w.title, w.first_author_family,"
    " CASE WHEN json_valid(w.bib_json)"
    "      THEN json_extract(w.bib_json, '$.authors') END,"
    " CASE WHEN json_valid(w.bib_json)"
    "      THEN json_extract(w.bib_json, '$.journal') END,"
    " CASE WHEN json_valid(w.bib_json)"
    "      THEN CAST(json_extract(w.bib_json, '$.year') AS TEXT) END,"
    " (SELECT group_concat(f.rel_path, ' ') FROM work_files wfx"
    "  JOIN files f ON f.id = wfx.file_id WHERE wfx.work_id = w.id)")

#: DDL for the index and its six triggers. Every write path — the Database API,
#: adopt.py's raw SQL, enrich.py's DOI re-resolution — goes through SQLite, so
#: triggers cover them all; no caller has to remember to call ``sync_work_fts``.
FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS works_fts USING fts5(
    {ddl_columns},
    tokenize='unicode61 remove_diacritics 2');

CREATE TRIGGER IF NOT EXISTS works_fts_ai AFTER INSERT ON works BEGIN
    INSERT OR REPLACE INTO works_fts(rowid, {columns}) VALUES ({values});
END;

CREATE TRIGGER IF NOT EXISTS works_fts_au AFTER UPDATE ON works BEGIN
    INSERT OR REPLACE INTO works_fts(rowid, {columns}) VALUES ({values});
END;

CREATE TRIGGER IF NOT EXISTS works_fts_ad AFTER DELETE ON works BEGIN
    DELETE FROM works_fts WHERE rowid = old.id;
END;

CREATE TRIGGER IF NOT EXISTS works_fts_wf_ai AFTER INSERT ON work_files BEGIN
    INSERT OR REPLACE INTO works_fts(rowid, {columns})
    SELECT {select} FROM works w WHERE w.id = new.work_id;
END;

CREATE TRIGGER IF NOT EXISTS works_fts_wf_ad AFTER DELETE ON work_files BEGIN
    INSERT OR REPLACE INTO works_fts(rowid, {columns})
    SELECT {select} FROM works w WHERE w.id = old.work_id;
END;

CREATE TRIGGER IF NOT EXISTS works_fts_files_au AFTER UPDATE OF rel_path ON files BEGIN
    INSERT OR REPLACE INTO works_fts(rowid, {columns})
    SELECT {select} FROM works w
    JOIN work_files wf2 ON wf2.work_id = w.id WHERE wf2.file_id = new.id;
END;
""".format(ddl_columns=_FTS_DDL_COLUMNS, columns=_FTS_COLUMNS,
           values=_FTS_VALUES, select=_FTS_SELECT)

#: Rebuild the whole index from ``works``. Used by the v3 migration only.
FTS_REBUILD_SQL = (
    "INSERT INTO works_fts(rowid, %s) SELECT %s FROM works w;" % (_FTS_COLUMNS, _FTS_SELECT))

#: Re-sync one work; the trigger body, callable from Python for tests/repair.
FTS_UPSERT_SQL = (
    "INSERT OR REPLACE INTO works_fts(rowid, %s) SELECT %s FROM works w WHERE w.id = ?;"
    % (_FTS_COLUMNS, _FTS_SELECT))

# --------------------------------------------------------------------------- #
# CJK hybrid index (Wave 15)
# --------------------------------------------------------------------------- #

#: Second FTS5 table, ``trigram`` tokenizer. ``unicode61`` treats a whole Chinese
#: sentence as one token, so ``MATCH '基因编辑'`` found nothing; ``trigram``
#: indexes every 3-character window and matches inside a phrase in milliseconds.
#: It is only useful for queries of >= 3 characters, which is why the browse API
#: keeps the LIKE path for 1–2 character Chinese queries.
CJK_FTS_TABLE = "works_fts_cjk"

_CJK_FTS_DDL_COLUMNS = ("work_id UNINDEXED, doi, title, first_author_family, authors,"
                        " journal, year, rel_paths, abstract, external_ids")
_CJK_FTS_COLUMNS = ("work_id, doi, title, first_author_family, authors,"
                    " journal, year, rel_paths, abstract, external_ids")

_CJK_FTS_EXTRA_VALUES = ", new.abstract, new.external_ids_json"
_CJK_FTS_EXTRA_SELECT = ", w.abstract, w.external_ids_json"

CJK_FTS_SQL = """
CREATE VIRTUAL TABLE IF NOT EXISTS works_fts_cjk USING fts5(
    {ddl_columns},
    tokenize='trigram');

CREATE TRIGGER IF NOT EXISTS works_fts_cjk_ai AFTER INSERT ON works BEGIN
    INSERT OR REPLACE INTO works_fts_cjk(rowid, {columns}) VALUES ({values});
END;

CREATE TRIGGER IF NOT EXISTS works_fts_cjk_au AFTER UPDATE ON works BEGIN
    INSERT OR REPLACE INTO works_fts_cjk(rowid, {columns}) VALUES ({values});
END;

CREATE TRIGGER IF NOT EXISTS works_fts_cjk_ad AFTER DELETE ON works BEGIN
    DELETE FROM works_fts_cjk WHERE rowid = old.id;
END;

CREATE TRIGGER IF NOT EXISTS works_fts_cjk_wf_ai AFTER INSERT ON work_files BEGIN
    INSERT OR REPLACE INTO works_fts_cjk(rowid, {columns})
    SELECT {select} FROM works w WHERE w.id = new.work_id;
END;

CREATE TRIGGER IF NOT EXISTS works_fts_cjk_wf_ad AFTER DELETE ON work_files BEGIN
    INSERT OR REPLACE INTO works_fts_cjk(rowid, {columns})
    SELECT {select} FROM works w WHERE w.id = old.work_id;
END;

CREATE TRIGGER IF NOT EXISTS works_fts_cjk_files_au AFTER UPDATE OF rel_path ON files BEGIN
    INSERT OR REPLACE INTO works_fts_cjk(rowid, {columns})
    SELECT {select} FROM works w
    JOIN work_files wf2 ON wf2.work_id = w.id WHERE wf2.file_id = new.id;
END;
""".format(ddl_columns=_CJK_FTS_DDL_COLUMNS, columns=_CJK_FTS_COLUMNS,
           values=_FTS_VALUES + _CJK_FTS_EXTRA_VALUES,
           select=_FTS_SELECT + _CJK_FTS_EXTRA_SELECT)

CJK_FTS_REBUILD_SQL = (
    "INSERT INTO works_fts_cjk(rowid, %s) SELECT %s FROM works w;"
    % (_CJK_FTS_COLUMNS, _FTS_SELECT + _CJK_FTS_EXTRA_SELECT))

CJK_FTS_UPSERT_SQL = (
    "INSERT OR REPLACE INTO works_fts_cjk(rowid, %s) SELECT %s FROM works w WHERE w.id = ?;"
    % (_CJK_FTS_COLUMNS, _FTS_SELECT + _CJK_FTS_EXTRA_SELECT))

#: Columns v4 adds to ``works``. ``external_ids_json`` is NOT NULL with a default
#: so ``ALTER TABLE`` can add it to a populated table without a table rebuild.
WORK_V4_COLUMNS = (
    ("fingerprint", "TEXT"),
    ("external_ids_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("abstract", "TEXT"),
    ("language", "TEXT"),
)

#: External-id keys strong enough to identify a work on their own. Ordered —
#: CSTR is the most specific, VIP the last resort. Wave 35A 在后面补了两个中文
#: 开放平台（NCPSSD / PubScholar）：它们的 id 同样一望即知属于哪篇文献。
STRONG_EXTERNAL_KEYS = ("cstr", "cnki_id", "wanfang_id", "vip_id",
                        "ncpssd_id", "pubscholar_id")

#: External-id column key → the ``job_items.doi_key`` namespace prefix it uses.
#: ``cstr:32123.14.abc`` in the key column means ``external_ids_json.cstr``.
#:
#: 维普的命名空间是 ``vip``：Wave 15 已经把它写进了 ``WORK_KEY_PREFIXES`` 与
#: ``list_unresolved_job_items`` 的连接条件，另起一个 ``cqvip:`` 只会让同一篇
#: 文献在库里长出第二个身份。
EXTERNAL_ID_NAMESPACES = {
    "cstr": "cstr",
    "cnki_id": "cnki",
    "wanfang_id": "wanfang",
    "vip_id": "vip",
    "ncpssd_id": "ncpssd",
    "pubscholar_id": "pubscholar",
}

#: ``job_items.doi_key`` carries one identifier per item and the column is NOT
#: NULL, so a work without a DOI stores a namespaced key instead. This tuple is
#: the single source of truth for those prefixes — the export bridge, the entry
#: bridge and the archive commit path all read it.
WORK_KEY_PREFIXES = ("fp:", "cstr:", "cnki:", "wanfang:", "vip:",
                     "ncpssd:", "pubscholar:")


def is_work_key(value) -> bool:
    """True when ``value`` is a namespaced work key rather than a DOI."""
    return str(value or "").strip().casefold().startswith(WORK_KEY_PREFIXES)

_FTS5_SUPPORTED: bool | None = None


def fts5_available() -> bool:
    """True when this SQLite build can create FTS5 virtual tables (cached)."""
    global _FTS5_SUPPORTED
    if _FTS5_SUPPORTED is None:
        probe = None
        try:
            probe = sqlite3.connect(":memory:")
            probe.execute("CREATE VIRTUAL TABLE _lm_probe USING fts5(x)")
            _FTS5_SUPPORTED = True
        except sqlite3.Error:
            _FTS5_SUPPORTED = False
        finally:
            if probe is not None:
                probe.close()
    return bool(_FTS5_SUPPORTED)


_TRIGRAM_SUPPORTED: bool | None = None


def fts5_trigram_available() -> bool:
    """True when FTS5 exists *and* supports ``tokenize='trigram'`` (cached).

    ``trigram`` arrived in SQLite 3.34. The bundled interpreter has it; an older
    system SQLite may not, and a missing tokenizer must degrade to LIKE search
    rather than fail the migration.
    """
    global _TRIGRAM_SUPPORTED
    if _TRIGRAM_SUPPORTED is None:
        if not fts5_available():
            _TRIGRAM_SUPPORTED = False
        else:
            probe = None
            try:
                probe = sqlite3.connect(":memory:")
                probe.execute(
                    "CREATE VIRTUAL TABLE _lm_trigram_probe USING fts5(x, tokenize='trigram')")
                _TRIGRAM_SUPPORTED = True
            except sqlite3.Error:
                _TRIGRAM_SUPPORTED = False
            finally:
                if probe is not None:
                    probe.close()
    return bool(_TRIGRAM_SUPPORTED)


def compute_work_fingerprint(*, title, first_author_family=None, year=None) -> str | None:
    """``fp:<16 hex>`` — a stable identity for a work with no DOI.

    Title is folded (NFKD, diacritics dropped, case-folded), stripped of every
    character that is not a letter, digit or CJK ideograph, then hashed together
    with the first author's family name and the 4-digit year. Chinese characters
    are preserved because stripping them would make ``基因编辑`` and ``基因表达``
    collide. Returns ``None`` when there is no usable title — a fingerprint of
    nothing is not an identity.
    """
    import hashlib

    def _core(value) -> str:
        decomposed = unicodedata.normalize("NFKD", str(value or ""))
        stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
        return "".join(ch for ch in stripped.casefold()
                       if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")

    title_key = _core(title)
    if not title_key:
        return None
    author_key = _core(first_author_family)
    year_key = ""
    try:
        year_int = int(year) if year not in (None, "") else None
    except (TypeError, ValueError):
        year_int = None
    if year_int is not None and 1000 <= year_int <= 3000:
        year_key = str(year_int)
    digest = hashlib.sha256(("%s|%s|%s" % (title_key, author_key, year_key)).encode("utf-8"))
    return "fp:" + digest.hexdigest()[:16]

#: Tables that must exist before ``user_version`` is trusted. A database that
#: claims version 2 but lost its tables (truncated, half-restored) still gets
#: the DDL run.
CORE_TABLES = frozenset({
    "libraries", "works", "files", "work_files", "jobs", "job_items",
    "identity_evidence", "validation_cache",
})

#: Filesystem types where SQLite's WAL shared-memory file is unsafe: the mmap
#: behind ``-shm`` is not coherent on removable exFAT/FAT32 volumes, and a
#: detached drive mid-write leaves the database corrupt.
NO_WAL_FILESYSTEMS = frozenset({"exfat", "fat32", "fat"})

#: DB files already checked by ``PRAGMA quick_check`` in this process, keyed by
#: normalised path and holding the (size, mtime) signature observed when the
#: connection closed. The GUI opens the database once per request, so without
#: this it would scan 100 MB on every single page load. A truncated or replaced
#: file no longer matches its signature and is checked again.
_VERIFIED_PATHS: dict = {}
_VERIFIED_GUARD = threading.Lock()

# Windows 的 PID 会被复用：一个已经退出的 litman 留下的 "36500" 完全可能在十分钟
# 后变成 smartscreen.exe。所以判活不能只看 PID，还要比进程创建时间。
PID_REUSE_TOLERANCE_SECONDS = 5.0

ITEM_STATES = ("PENDING", "RUNNING", "DOWNLOADED", "VERIFIED", "SUCCESS", "FAILED", "SKIPPED")
TERMINAL_STATES = ("SUCCESS", "FAILED", "SKIPPED")

# 同一进程内的活跃锁：同进程二次打开同一库必须立刻拒绝（跨进程交给 O_EXCL）。
_ACTIVE_LOCK_PATHS: set = set()
_ACTIVE_LOCK_GUARD = threading.Lock()


class DatabaseError(RuntimeError):
    """Stable failure code plus a human detail string."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def schema_sql() -> str:
    return resources.files(__package__).joinpath("schema_v1.sql").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 卷文件系统探测：WAL 在 exFAT/FAT32 上会写出不可信的 -shm，必须换成 DELETE
# --------------------------------------------------------------------------- #

def _volume_filesystem(db_path: Path) -> str | None:
    """Filesystem name of the volume holding *db_path*, or ``None`` if unknown.

    Windows-only; every failure path returns ``None`` so a locked-down or
    unusual environment simply keeps SQLite's default WAL.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        drive = os.path.splitdrive(os.path.abspath(str(db_path)))[0]
        if not drive:
            return None
        root = ctypes.c_wchar_p(drive + os.sep)
        volume_name = ctypes.create_unicode_buffer(261)
        fs_name = ctypes.create_unicode_buffer(261)
        serial = wintypes.DWORD()
        max_component = wintypes.DWORD()
        flags = wintypes.DWORD()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ok = kernel32.GetVolumeInformationW(
            root, volume_name, 261, ctypes.byref(serial), ctypes.byref(max_component),
            ctypes.byref(flags), fs_name, 261)
        if not ok:
            return None
        name = (fs_name.value or "").strip()
        return name or None
    except Exception:  # noqa: BLE001 - no kernel32/odd path: keep the default
        return None


def _safe_journal_mode(db_path: Path) -> str:
    """``DELETE`` on removable exFAT/FAT32, ``WAL`` everywhere else.

    On those volumes the ``-shm`` mmap is not coherent and a drive pulled
    mid-transaction corrupts the database. ``DELETE`` is slower but survives;
    on NTFS (and anything we cannot identify) WAL stays.
    """
    name = _volume_filesystem(db_path)
    if name and name.strip().casefold() in NO_WAL_FILESYSTEMS:
        return "DELETE"
    return "WAL"


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


def _path_signature(path: Path) -> str:
    """Identity of *one specific file state*: path + byte size + mtime."""
    key = _path_key(path)
    try:
        stat = path.stat()
    except OSError:
        return key
    return "%s|%d|%d" % (key, stat.st_size, stat.st_mtime_ns)


def _remember_verified(path: Path) -> None:
    """Called after a healthy connection closes — the file is final by then."""
    with _VERIFIED_GUARD:
        _VERIFIED_PATHS[_path_key(path)] = _path_signature(path)


def _verified_signature(path: Path) -> str | None:
    with _VERIFIED_GUARD:
        return _VERIFIED_PATHS.get(_path_key(path))


def _forget_verified(path: Path | None) -> None:
    """A failed check must not leave the path cached as healthy."""
    if path is None:
        return
    with _VERIFIED_GUARD:
        _VERIFIED_PATHS.pop(_path_key(path), None)


# --------------------------------------------------------------------------- #
# 进程存活探测（纯标准库；探测不出来就诚实地说"不知道"，绝不猜成"已死"）
# --------------------------------------------------------------------------- #

def _lock_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(str(path)))


_WIN32_API = None


def _load_win32():
    """惰性加载 kernel32 原型；失败返回 None（非 Windows / 受限环境）。"""
    global _WIN32_API
    if _WIN32_API is not None:
        return _WIN32_API or None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE,
                                                ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.GetProcessTimes.argtypes = (
            wintypes.HANDLE, ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME))
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        _WIN32_API = (ctypes, wintypes, kernel32)
    except Exception:  # noqa: BLE001 - 没有 kernel32 就退回"不知道"
        _WIN32_API = False
    return _WIN32_API or None


def _win32_probe(pid: int):
    """返回 ``(alive, started_at)``；alive 为 None 表示无权/无法判断。"""
    api = _load_win32()
    if api is None:
        return None, None
    ctypes, wintypes, kernel32 = api
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_INVALID_PARAMETER = 87
    ERROR_ACCESS_DENIED = 5
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        err = ctypes.get_last_error()
        if err == ERROR_INVALID_PARAMETER:
            return False, None            # 没有这个 PID：已退出
        if err == ERROR_ACCESS_DENIED:
            return True, None             # 活着，但是受保护的系统进程
        return None, None
    try:
        code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return None, None
        if code.value != STILL_ACTIVE:
            return False, None            # 僵尸/已退出
        creation, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if not kernel32.GetProcessTimes(handle, ctypes.byref(creation),
                                        ctypes.byref(exited), ctypes.byref(kernel),
                                        ctypes.byref(user)):
            return True, None
        ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
        if ticks <= 0:
            return True, None
        return True, ticks / 10_000_000.0 - 11_644_473_600.0
    finally:
        kernel32.CloseHandle(handle)


def _posix_probe(pid: int):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except PermissionError:
        return True, _posix_start_time(pid)
    except OSError:
        return None, None
    return True, _posix_start_time(pid)


def _posix_start_time(pid: int):
    """Linux 上从 /proc 读进程启动时刻；其它 POSIX 返回 None（只用判活）。"""
    try:
        with open("/proc/%d/stat" % pid, "rb") as stream:
            data = stream.read()
        fields = data[data.rindex(b")") + 2:].split()
        start_ticks = float(fields[19])
        with open("/proc/uptime", "r", encoding="ascii") as stream:
            uptime = float(stream.read().split()[0])
        ticks_per_second = float(os.sysconf("SC_CLK_TCK"))
        return time.time() - uptime + start_ticks / ticks_per_second
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def _probe_process(pid: int):
    """``(alive, started_at)``；alive=None 表示无法判断，调用方须保守处理。

    单独成函数是为了让测试能注入"PID 已被复用"的现场。
    """
    if not isinstance(pid, int) or pid <= 0:
        return False, None
    if sys.platform == "win32":
        return _win32_probe(pid)
    return _posix_probe(pid)


def _own_process_started_at():
    alive, started = _probe_process(os.getpid())
    return started if alive else None


class Database:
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

    # -- lifecycle ---------------------------------------------------------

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

    # -- FTS maintenance ---------------------------------------------------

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

    # -- transactions ------------------------------------------------------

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

    # -- libraries ---------------------------------------------------------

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

    # -- jobs --------------------------------------------------------------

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

    # -- approvals (R6-40B / R7-48A) ---------------------------------------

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

    # -- file operations (A-23) --------------------------------------------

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

    # -- backups (R6-37B) --------------------------------------------------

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

    # -- integrity ---------------------------------------------------------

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


    # -- M2: acquisition telemetry and job state --------------------------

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



    # -- M3: validation cache and identity evidence ------------------------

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

    # -- M4: works / files / links -----------------------------------------

    def get_library(self, library_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT id, name, root_path, relocatable FROM libraries WHERE id = ?",
            (library_id,)).fetchone()
        return dict(row) if row else None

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


def _merge_bib(existing_json, year, incoming: dict) -> str:
    """Merge structured bibliographic provenance without erasing earlier facts.

    Empty strings / empty containers in ``incoming`` are skipped: a partial
    update (only a DOI was known) must not blank out authors or journal that a
    previous, better-informed pass recorded.
    """
    base = {}
    if existing_json:
        try:
            parsed = json.loads(existing_json)
            if isinstance(parsed, dict):
                base = parsed
        except (TypeError, ValueError):
            base = {}
    for key, value in (incoming or {}).items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        base[key] = value
    if year is not None:
        base["year"] = year
    elif "year" not in base:
        base["year"] = None
    return json.dumps(base, sort_keys=True, default=str)


def _merge_external_ids(existing_json, incoming: dict) -> str:
    """Union of external identifiers; an existing value is never erased.

    ``cstr`` / ``cnki_id`` / ``wanfang_id`` / ``vip_id`` / ``arxiv`` / ``pmid``
    all live in one JSON object. A later pass that only knows the CNKI id must
    not drop the CSTR recorded earlier, so empty values never overwrite.
    """
    base = {}
    if existing_json:
        try:
            parsed = json.loads(existing_json)
            if isinstance(parsed, dict):
                base = {str(key): str(value) for key, value in parsed.items()
                        if str(value or "").strip()}
        except (TypeError, ValueError):
            base = {}
    for key, value in (incoming or {}).items():
        key_text = str(key or "").strip()
        value_text = str(value or "").strip()
        if not key_text or not value_text:
            continue
        base[key_text] = value_text
    return json.dumps(base, sort_keys=True, ensure_ascii=False)


def _find_work_by_external_ids(conn, incoming: dict):
    """First row whose stored external id equals one of the incoming strong ids.

    Tried in :data:`STRONG_EXTERNAL_KEYS` order so a work carrying both a CSTR
    and a CNKI number is found by the more specific identifier.
    """
    for key in STRONG_EXTERNAL_KEYS:
        value = str(incoming.get(key) or "").strip()
        if not value:
            continue
        row = conn.execute(
            "SELECT id, isbn, bib_json, external_ids_json, abstract, language, fingerprint"
            " FROM works WHERE json_valid(external_ids_json)"
            " AND json_extract(external_ids_json, ?) = ? LIMIT 1",
            ("$." + key, value)).fetchone()
        if row is not None:
            return row
    return None


class _nullctx:
    """Tiny adapter so a caller-supplied connection can join an outer transaction."""

    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *exc_info):
        return False
