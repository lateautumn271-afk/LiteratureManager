"""Short-lived database access for the GUI (V3.0-M1).

The GUI must never sit on ``data/.litman.lock``: the embedded terminal runs
``CodeBuddy`` which may call ``litman-cli.exe export`` or
``manual-import`` at any moment, and those commands take the same lock. So every
request opens its own :class:`Database`, reads, and closes immediately.

``_OPEN_GUARD`` serialises opens inside this process — :class:`Database`
deliberately refuses a second concurrent holder of the same lock, even inside
one process, so short connections are queued rather than raced.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

from litman.db import Database, DatabaseError
from litman.db.database import DB_FILENAME, LOCK_FILENAME

_OPEN_GUARD = threading.Lock()

# V3.0-M2: Stage-2 runs in its own thread and legitimately holds the lock for the
# whole batch. While it does, a read-only request must fail *instantly* instead of
# queueing behind it — the UI has a live progress socket for that window.
_STAGE2_BUSY = threading.Event()

# V3.1 Wave 9: an adoption scan is a completely different animal from a Stage-2
# batch. Stage-2 owns the lock for minutes and the UI has a progress socket, so
# failing fast was the honest answer. An adopt scan holds the lock only while it
# records a batch of rows and then spends most of its time walking the disk — the
# UI must keep browsing the library *while* it runs, and the old code both lied
# ("stage-2 batch is running") and blanked the works table. A separate flag lets
# read-only handlers open a ``mode=ro`` connection instead of refusing.
_ADOPT_BUSY = threading.Event()

# V3.1 Wave 12: a plan or an apply now runs on a task thread and legitimately
# owns the database for minutes (15k ``stat`` calls, then 1,248 fsyncs). Without
# a flag every browse request would queue behind it on ``_OPEN_GUARD`` and the UI
# would look frozen while its own progress bar kept ticking — the exact
# contradiction the wave set out to remove. Same treatment as an adopt scan:
# reads fall back to ``mode=ro``, writes refuse immediately with a reason.
_MAINTENANCE_BUSY = threading.Event()


def set_stage2_busy(flag: bool) -> None:
    """Called by :class:`PipelineManager` around its run; never by request handlers."""
    if flag:
        _STAGE2_BUSY.set()
    else:
        _STAGE2_BUSY.clear()


def stage2_busy() -> bool:
    return _STAGE2_BUSY.is_set()


def set_adopt_busy(flag: bool) -> None:
    """Called by :class:`AdoptManager` around its scan; never by request handlers."""
    if flag:
        _ADOPT_BUSY.set()
    else:
        _ADOPT_BUSY.clear()


def adopt_busy() -> bool:
    return _ADOPT_BUSY.is_set()


def any_batch_busy() -> bool:
    """True when some background batch currently owns (or is about to own) the lock."""
    return (_STAGE2_BUSY.is_set() or _ADOPT_BUSY.is_set()
            or _MAINTENANCE_BUSY.is_set())


def set_maintenance_busy(flag: bool) -> None:
    """Called by the plan/apply task worker around its run; never by a handler."""
    if flag:
        _MAINTENANCE_BUSY.set()
    else:
        _MAINTENANCE_BUSY.clear()


def maintenance_busy() -> bool:
    return _MAINTENANCE_BUSY.is_set()


def lock_path(portable_root: Path | str) -> Path:
    return Path(portable_root).expanduser().resolve() / "data" / LOCK_FILENAME


def db_locked(portable_root: Path | str) -> bool:
    """True when a lock file exists — informational only, never used to skip IO."""
    try:
        return lock_path(portable_root).exists()
    except OSError:
        return False


@contextmanager
def short_db(portable_root: Path | str):
    """Open ``Database`` for one request and release it on exit.

    Raises ``E_DB_LOCKED`` immediately when a Stage-2 batch owns the lock: waiting
    would block a request thread until the batch ends, and the frontend already
    streams progress over ``/ws/pipeline``.

    An adoption scan gets its own code path (:func:`short_readonly_db`) so a
    browse request does not lie about *why* it was refused.

    Do not nest: the inner open would see this process as the lock holder and
    raise ``E_DB_LOCKED``.
    """
    if _STAGE2_BUSY.is_set():
        raise DatabaseError("E_DB_LOCKED", "stage-2 batch is running")
    if _ADOPT_BUSY.is_set():
        raise DatabaseError("E_DB_LOCKED", "adoption scan is running")
    if _MAINTENANCE_BUSY.is_set():
        raise DatabaseError("E_DB_LOCKED", "organise/apply is running")
    with owned_db(portable_root) as database:
        yield database


@contextmanager
def owned_db(portable_root: Path | str):
    """The single connection a maintenance task owns for its whole run.

    Identical to :func:`short_db` minus the busy checks — the task *is* the
    reason those checks exist, so it must be able to open the database after it
    has raised its own flag.
    """
    with _OPEN_GUARD:
        # ``verify=False``: opening a connection must not run ``PRAGMA
        # quick_check`` on the request thread. On a 100 MB database that was
        # 2.87 s of the very first page load; the app now does the same check on
        # a background thread at startup and reports it over /api/health.
        # CLI commands and tests keep ``verify="auto"`` (the Database default).
        database = Database(portable_root, verify=False)
        try:
            yield database
        finally:
            database.close()


class _ReadOnlyDatabase:
    """Minimal read-only facade over a ``mode=ro`` SQLite connection.

    Deliberately *not* a :class:`Database`: it takes no ``.litman.lock``, runs no
    ``PRAGMA journal_mode`` and no DDL, so it can read while the adopt thread
    holds the write lock. Only the four methods the read-only handlers use are
    implemented — an accidental write through this object fails loudly at the
    SQLite layer rather than silently racing the scan.
    """

    def __init__(self, portable_root: Path | str) -> None:
        self.root = Path(portable_root).expanduser().resolve()
        self.path = self.root / "data" / DB_FILENAME
        if not self.path.is_file():
            raise DatabaseError("E_DB_LOCKED", "adoption scan is running")
        try:
            conn = sqlite3.connect(
                "file:%s?mode=ro" % self.path.as_posix(), uri=True, timeout=5.0,
                check_same_thread=False)
        except sqlite3.Error as exc:
            raise DatabaseError("E_DB_LOCKED", "adoption scan is running") from exc
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.Error as exc:
            conn.close()
            raise DatabaseError("E_DB_LOCKED", "adoption scan is running") from exc
        self._conn = conn
        self._closed = False

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    # -- the four reads the GUI needs while adopt runs ---------------------

    def list_libraries(self) -> list:
        rows = self._conn.execute(
            "SELECT id, name, root_path, relocatable FROM libraries ORDER BY id").fetchall()
        return [dict(row) for row in rows]

    def get_library(self, library_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT id, name, root_path, relocatable FROM libraries WHERE id = ?",
            (library_id,)).fetchone()
        return dict(row) if row else None

    def get_latest_job_id(self, library_id: str | None = None) -> int | None:
        if library_id:
            row = self._conn.execute(
                "SELECT id FROM jobs WHERE library_id = ? ORDER BY id DESC LIMIT 1",
                (library_id,)).fetchone()
        else:
            row = self._conn.execute(
                "SELECT id FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
        return int(row["id"]) if row is not None else None

    def get_job_summary(self, job_id: int) -> dict:
        rows = self._conn.execute(
            "SELECT state, COUNT(*) AS n FROM job_items WHERE job_id = ? GROUP BY state",
            (job_id,)).fetchall()
        counts = {row["state"]: row["n"] for row in rows}
        return {"job_id": job_id, "total": sum(counts.values()), "by_state": counts,
                "verified_archived": "NOT_CHECKED"}


@contextmanager
def short_readonly_db(portable_root: Path | str):
    """Read-only access for UI browsing.

    * Stage-2 window — refuse instantly (the UI has a progress socket).
    * Adopt window — open ``mode=ro`` and keep every read working.
    * Otherwise — the normal short-lived ``Database``.
    """
    if _STAGE2_BUSY.is_set():
        raise DatabaseError("E_DB_LOCKED", "stage-2 batch is running")
    if _ADOPT_BUSY.is_set() or _MAINTENANCE_BUSY.is_set():
        database = _ReadOnlyDatabase(portable_root)
        try:
            yield database
        finally:
            database.close()
        return
    with short_db(portable_root) as database:
        yield database


def read_overview(portable_root: Path | str) -> dict:
    """One-shot snapshot for the dashboard. Lock is gone when this returns.

    Uses the read-only path so the dashboard keeps ticking while an adoption
    scan runs (it only needs ``libraries``/``works``/``files`` counts).
    """
    with short_readonly_db(portable_root) as database:
        libraries = database.list_libraries()
        counts = {}
        for table in ("works", "files", "job_items"):
            try:
                counts[table] = int(
                    database._conn.execute(
                        "SELECT COUNT(*) AS n FROM %s" % table).fetchone()["n"])
            except Exception:  # noqa: BLE001 - an older DB may lack a table
                counts[table] = 0
        latest = None
        job_id = database.get_latest_job_id()
        if job_id is not None:
            row = database._conn.execute(
                "SELECT id, kind, stage, state, updated_at FROM jobs WHERE id = ?",
                (job_id,)).fetchone()
            summary = database.get_job_summary(job_id)
            if row is not None:
                latest = {
                    "id": row["id"],
                    "kind": row["kind"],
                    "stage": row["stage"],
                    "state": row["state"],
                    "updated_at": row["updated_at"],
                    "total": summary["total"],
                    "by_state": summary["by_state"],
                }
        return {
            "ok": True,
            "libraries": len(libraries),
            "library_names": [item.get("name") for item in libraries][:8],
            "works": counts["works"],
            "files": counts["files"],
            "job_items": counts["job_items"],
            "latest_job": latest,
        }


def safe_overview(portable_root: Path | str) -> dict:
    """``read_overview`` that degrades to a code instead of a 500."""
    try:
        return read_overview(portable_root)
    except DatabaseError as exc:
        return {"ok": False, "error": exc.code, "detail": exc.detail}
    except Exception as exc:  # noqa: BLE001 - the dashboard must still render
        return {"ok": False, "error": type(exc).__name__, "detail": str(exc)}
