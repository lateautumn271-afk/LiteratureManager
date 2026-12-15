"""Plumbing shared by the three library API slices.

Split out of ``library_api`` in Wave 13. This is deliberately not a feature
module: ``_json``, ``_read_json`` and the ``DatabaseError`` -> HTTP mapping are
needed by browse, plan and adopt alike, and parking them in any one of those
would force the other two to import a sibling sideways. ``library_api`` remains
the public facade and re-exports every name below.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from aiohttp import web

from ..db import DatabaseError
from . import db_access
from .http_utils import (
    db_failure as _db_failure,
    db_status as _db_status,
    json_response as _json,
    read_json as _read_json,
)

LIBRARY_ID_RE = re.compile(r"^[a-z][a-z0-9._-]{0,39}$")
WORK_STATES = ("all", "present", "missing")
DEFAULT_LIMIT = 100
MAX_LIMIT = 500

#: Injected by :func:`add_routes`; tests swap the opener so no reader is spawned.
OPENER = web.AppKey("library_opener", object)
ROOT = web.AppKey("library_root", Path)
ADOPT = web.AppKey("library_adopt", object)

#: The probe is a courtesy check, not a scan: 0.35 s / 400 paths, whichever
#: comes first, and it runs on a worker thread so the event loop keeps serving.
PROBE_BUDGET_SECONDS = 0.35
PROBE_MAX_PATHS = 400
PROBE_SKIP_DIRS = frozenset({"_imported", "__pycache__", ".git", ".staging", "node_modules"})

#: Below this many links the exact "how many works have no file on disk" is
#: cheap enough to answer on every request; above it the answer would require
#: one ``stat`` per file (15k syscalls on a removable drive), so the page
#: reports ``missing: null`` instead of freezing the UI to count it.
MISSING_STAT_BUDGET_FILES = 500



def default_opener(path: str) -> None:
    """Hand a path to the OS default application (never used in tests)."""
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606 - local file, user-initiated
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])  # noqa: S603,S607
    else:
        subprocess.Popen(["xdg-open", path])  # noqa: S603,S607


def _int_or(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _library_exists(root_key: Path, library_id: str) -> bool:
    with db_access.short_db(root_key) as database:
        return database.get_library(library_id) is not None
