"""Short-lived database access for the GUI (V3.0-M1).

The GUI must never sit on ``data/.litman.lock``: the embedded terminal runs
``CodeBuddy`` which may call ``LiteratureManager.exe export`` or
``manual-import`` at any moment, and those commands take the same lock. So every
request opens its own :class:`Database`, reads, and closes immediately.

``_OPEN_GUARD`` serialises opens inside this process — :class:`Database`
deliberately refuses a second concurrent holder of the same lock, even inside
one process, so short connections are queued rather than raced.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from pathlib import Path

from litman.db import Database, DatabaseError
from litman.db.database import LOCK_FILENAME

_OPEN_GUARD = threading.Lock()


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

    Do not nest: the inner open would see this process as the lock holder and
    raise ``E_DB_LOCKED``.
    """
    with _OPEN_GUARD:
        database = Database(portable_root)
        try:
            yield database
        finally:
            database.close()


def read_overview(portable_root: Path | str) -> dict:
    """One-shot snapshot for the dashboard. Lock is gone when this returns."""
    with short_db(portable_root) as database:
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
