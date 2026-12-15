"""Library management, read-only browsing, PDF opening and two-phase plans.

This module is the **public facade** for the M3 library surface. In Wave 13 the
1,347-line original was split into three cohesive slices plus one plumbing
module; nothing here does work of its own:

* :mod:`~litman.server.library_shared` — ``_json`` / ``_read_json``, the
  ``DatabaseError`` -> HTTP mapping, the ``web.AppKey`` s, and the limits all
  three slices quote (page size, probe budget, missing-``stat`` budget).
* :mod:`~litman.server.library_browse_api` — registration, ``/works`` search
  (FTS5 with a LIKE fallback), single-level ``/browse``, ``/open-file``,
  ``/open-dir``, the bounded ``/unindexed-probe`` and the Wave-20
  ``DELETE /api/libraries/{id}`` deregistration.
* :mod:`~litman.server.library_plan_api` — ``/plan``, ``/apply`` and their
  ``/start`` twins, i.e. everything that writes an ADR-0003 approval.
* :mod:`~litman.server.library_adopt_api` — :class:`AdoptManager` and the three
  adoption endpoints.

The four rules the surface has always obeyed still hold, and they hold in the
slices named above:

* **Every handler goes through :func:`db_access.short_db`; pure reads go through
  :func:`db_access.short_readonly_db`.** A connection is taken for one request
  and released before the response leaves — the embedded terminal may call
  ``export`` at any moment and must never see ``E_DB_LOCKED`` because a browser
  tab is idle.
* **Browsing is read-only.** ``/works`` never hashes, validates or touches a
  file: it stats ``rel_path`` to answer "does this row still exist on disk",
  because the DB is not allowed to claim what it cannot see.
* **Destructive work is two-phase (ADR-0003).** ``/plan`` produces a read-only
  plan file and nothing else; ``/apply`` refuses to run without a non-empty
  human summary, records a one-shot approval and only then calls the existing
  :func:`litman.archive.apply_plan`. There is no ``--yes`` path anywhere.
* **Opening a PDF is an authorisation check, not a convenience.** The requested
  path must resolve inside the library's registered ``root_path``, must still be
  a file and must end in ``.pdf``. The opener itself is injectable so offline
  tests never launch a PDF reader.

Every symbol the slices define is re-exported here, so ``from
litman.server.library_api import X`` keeps working for callers and tests that
predate the split.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable

from aiohttp import web

from . import library_adopt_api as _adopt_slice
from . import library_browse_api as _browse_slice
from . import library_plan_api as _plan_slice
from .library_adopt_api import (
    AdoptManager,
    _adopt_cancel,
    _adopt_start,
    _adopt_status,
    _parse_stamp,
    _utc_now,
    _with_derived_progress,
)
from .library_browse_api import (
    REMOVE_WORKS_LIMIT,
    _FTS_CLAUSE,
    _HINT_CHUNK,
    _absorb_hints,
    _bib,
    _browse,
    _browse_hints,
    _cell,
    _choose_search,
    _cjk_fts_query,
    _cjk_fts_ready,
    _count_links,
    _count_with,
    _count_works,
    _create_library,
    _create_library_payload,
    _delete_library,
    _delete_library_payload,
    _entry_present,
    _external_ids,
    _fts_query,
    _fts_ready,
    _has_cjk,
    _library_counts,
    _library_id_from,
    _library_works,
    _like_pattern,
    _matches,
    _missing_works,
    _open_dir,
    _open_dir_payload,
    _open_file,
    _open_file_payload,
    _page_of,
    _primary_abs_path,
    _probe_payload,
    # Wave 47A：从某库移除选中文献的索引记录（只删 DB，不碰磁盘）。
    _remove_library_works,
    _remove_library_works_payload,
    _resolve_relative_dir,
    _rows_to_entries,
    _search_clause,
    _trigram_eligible,
    _truthy,
    _unindexed_probe,
    _work_rows,
    _works_payload,
    _year_key,
)
from .library_plan_api import (
    PLAN_FILE_RE,
    PLAN_KINDS,
    _apply,
    _apply_payload,
    _apply_start,
    _apply_task,
    _apply_with,
    # Wave 42A：跨库迁移（ADR-0003 审批门）也落在这个切片里，门面照样导出。
    _migrate_execute,
    _migrate_failure,
    _migrate_plan,
    _plan,
    _plan_error_status,
    _plan_open,
    _plan_open_payload,
    _plan_payload,
    _plan_start,
    _plan_task,
    _plan_with,
    _read_plan_request,
    _task_conflict,
)
from .library_shared import (
    ADOPT,
    DEFAULT_LIMIT,
    LIBRARY_ID_RE,
    MAX_LIMIT,
    MISSING_STAT_BUDGET_FILES,
    OPENER,
    PROBE_BUDGET_SECONDS,
    PROBE_MAX_PATHS,
    PROBE_SKIP_DIRS,
    ROOT,
    WORK_STATES,
    _db_failure,
    _db_status,
    _int_or,
    _json,
    _library_exists,
    _read_json,
    default_opener,
)


def _browse_payload(root_key: Path, library_id: str, raw_path) -> tuple:
    """Compatibility wrapper for the one function a test patches through here.

    ``tests/test_v30_wave6_perf.py`` does ``mock.patch.object(library_api,
    "_browse_hints")`` and then calls ``library_api._browse_payload(...)``, which
    only keeps working if the hint lookup is resolved in *this* namespace. The
    slice therefore takes ``hints_of`` as an argument and this wrapper supplies
    the (possibly patched) name.
    """
    return _browse_slice._browse_payload(root_key, library_id, raw_path,
                                         hints_of=_browse_hints)


def add_routes(app: web.Application, portable_root: Path | str, *,
               opener: Callable[[str], None] | None = None) -> None:
    """Mount the M3 library endpoints. ``opener`` exists for offline tests."""
    app[ROOT] = Path(portable_root).expanduser().resolve()
    app[OPENER] = opener or default_opener
    app[ADOPT] = AdoptManager()
    # Registration order is preserved slice by slice. aiohttp matches in order,
    # so the literals that matter (``/api/libraries``, ``.../adopt/status``,
    # ``.../adopt/cancel``, ``.../plans/open``) must never sit behind a pattern
    # that could swallow them; none of the ``{lib_id}`` patterns below can match
    # those three-segment paths, because their second segment (``adopt`` or
    # ``plans``) is not a suffix any slice declares.
    _browse_slice.add_routes(app)
    _adopt_slice.add_routes(app)
    _plan_slice.add_routes(app)


__all__ = [
    # facade
    "add_routes", "default_opener",
    # constants and keys
    "ADOPT", "DEFAULT_LIMIT", "LIBRARY_ID_RE", "MAX_LIMIT",
    "MISSING_STAT_BUDGET_FILES", "OPENER", "PROBE_BUDGET_SECONDS",
    "PROBE_MAX_PATHS", "PROBE_SKIP_DIRS", "ROOT", "WORK_STATES",
    "PLAN_KINDS", "PLAN_FILE_RE",
    # shared plumbing
    "_json", "_read_json", "_db_status", "_db_failure", "_plan_error_status",
    "_int_or", "_library_exists",
    # browse slice
    "_library_id_from", "_bib", "_work_rows", "_rows_to_entries", "_like_pattern",
    "_search_clause", "_FTS_CLAUSE", "_fts_query", "_fts_ready", "_count_with",
    "_choose_search", "_count_works", "_count_links", "_missing_works", "_page_of",
    "_year_key", "_matches", "_entry_present",
    "_create_library_payload", "_create_library", "_works_payload", "_library_works",
    "_open_file_payload", "_open_file", "_resolve_relative_dir", "_HINT_CHUNK",
    "_browse_hints", "_absorb_hints", "_browse_payload", "_browse",
    "_open_dir_payload", "_open_dir", "_probe_payload", "_unindexed_probe",
    "_delete_library", "_delete_library_payload", "_truthy", "_library_counts",
    "REMOVE_WORKS_LIMIT", "_remove_library_works", "_remove_library_works_payload",
    # plan slice
    "_plan_with", "_plan_payload", "_plan_task", "_apply_with", "_apply_payload",
    "_apply_task", "_read_plan_request", "_task_conflict", "_plan", "_plan_start",
    "_apply", "_apply_start", "_plan_open_payload", "_plan_open",
    # adopt slice
    "AdoptManager", "_parse_stamp", "_with_derived_progress",
    "_adopt_start", "_adopt_status", "_adopt_cancel",
]
