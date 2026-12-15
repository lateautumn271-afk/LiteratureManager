"""SQLite database helpers: constants, schema SQL, process/volume probes, merges.

P2 Wave 49A 自 ``database.py`` 拆出；``database.py`` 继续完整 re-export 本模块所有
符号，行为与锚点（``_probe_process``/``_volume_filesystem``/``schema_sql``）不变。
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
    _live = sys.modules.get("litman.db.database")
    _probe = getattr(_live, "_volume_filesystem", _volume_filesystem) \
        if _live is not None else _volume_filesystem
    name = _probe(db_path)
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
    _live = sys.modules.get("litman.db.database")
    _probe = getattr(_live, "_probe_process", _probe_process) \
        if _live is not None else _probe_process
    alive, started = _probe(os.getpid())
    return started if alive else None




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
