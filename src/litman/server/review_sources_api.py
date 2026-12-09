"""Review desk, report export, source registry and runtime settings (V3.0-M3).

The whole module is a thin, honest shell over code that already exists:

* jobs/items/validation come from the same tables the TUI reads;
* exports call :mod:`litman.reporting.exporter` verbatim;
* the source list is :func:`litman.acquisition.source_registry.list_sources`, and
  toggling is :func:`set_source_enabled` — which returns ``E_SHADOW_RISK_ACK_REQUIRED``
  for ``scihub`` unless the caller passes ``acknowledge_risk`` (ADR-0005), and
  refuses to import a disabled plugin.

Two invariants deserve their own paragraph:

**Zero secret material leaves this module.** For every declared environment
variable we return ``{"name": ..., "present": bool}`` and nothing else — not the
value, not its length, not a prefix. ``proxy_url`` is normalised by
``PortableConfig`` (credentials are rejected at write time) and is additionally
stripped here in case an older settings file predates that rule.

**Every request opens its own short-lived ``Database``.** Reports and review
queries run inside :func:`db_access.short_db`, so ``.litman.lock`` is gone before
the response is written.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Callable
from urllib.parse import urlsplit, urlunsplit

from aiohttp import web

from ..acquisition import source_registry
from ..db import DatabaseError
from ..portable import (
    LAST_RESORT_SOURCES,
    PREFETCH_MAX,
    PREFETCH_MIN,
    SENSITIVE_KEY,
    PortableConfig,
    PortableError,
    init_portable_root,
    load_config,
    save_config,
)
from ..reporting import export_doi_lists, export_job_report, export_unresolved_manifest
from . import db_access
from .library_api import default_opener

ROOT = web.AppKey("review_root", Path)
OPENER = web.AppKey("review_opener", object)
CONFIG_HOOK = web.AppKey("review_config_hook", object)
#: Reads environment variables from the registry (Windows only). Tests replace it
#: with a pure-Python double so ``refresh_env`` never touches the real registry.
ENV_REFRESHER = web.AppKey("review_env_refresher", object)

REPORT_FORMATS = ("csv", "json", "txt", "unresolved", "doi")
ATTENTION_STAGES = ("NEED_REVIEW", "NEED_APPROVAL")
REVIEW_STATES = ("all", "attention", "NEED_REVIEW", "FAILED", "NEED_APPROVAL",
                 "SINGLE_PAGE_PREVIEW", "SUCCESS")
RUNTIME_KEYS = ("workflow_mode", "proxy_url", "prefetch_concurrency")


def _json(payload: dict, status: int = 200) -> web.Response:
    return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})


async def _read_json(request: web.Request) -> dict:
    if not request.can_read_body:
        return {}
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise web.HTTPBadRequest(text=json.dumps(
            {"ok": False, "error": "E_BAD_JSON"}, ensure_ascii=False),
            content_type="application/json") from None
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(text=json.dumps(
            {"ok": False, "error": "E_BAD_JSON"}, ensure_ascii=False),
            content_type="application/json")
    return payload


def _db_status(error: DatabaseError) -> int:
    return 409 if error.code == "E_DB_LOCKED" else 503


def _db_failure(error: DatabaseError) -> web.Response:
    return _json({"ok": False, "error": error.code, "detail": error.detail,
                  "busy": error.code == "E_DB_LOCKED"},
                 _db_status(error))


def _sanitize_proxy(url: str | None) -> tuple:
    """``(display_url, had_credentials)`` — never echo a password back."""
    if not url:
        return None, False
    parts = urlsplit(url)
    if not (parts.username or parts.password):
        return url, False
    host = parts.hostname or ""
    if parts.port:
        host = "%s:%d" % (host, parts.port)
    return urlunsplit((parts.scheme, host, parts.path, "", "")), True


def _env_diagnostics(entry: dict) -> list:
    """Declared variable names plus three booleans — the value never leaves the box.

    ``missing`` answers a narrower question than "is it empty": it is true only
    when this exact name is the reason the source cannot run (i.e. it appears in
    the registry's ``missing_env``). Equivalent aliases and truly optional knobs
    therefore stay neutral instead of screaming "missing" next to a healthy
    source — ``UNPAYWALL_EMAIL ✓`` must not be accompanied by a yellow
    ``LM_UNPAYWALL_EMAIL 缺失``.
    """
    required = [str(name) for name in (entry.get("required_env") or [])]
    optional = [str(name) for name in (entry.get("optional_env") or [])]
    blocking = {str(name) for name in (entry.get("missing_env") or [])}
    seen, out = set(), []
    for name in required + optional:
        if name in seen:
            continue
        seen.add(name)
        present = bool((os.environ.get(name) or "").strip())
        out.append({
            "name": name,
            "present": present,
            "required": name in required,
            "missing": (not present) and name in blocking,
        })
    return out


#: Registry locations that hold the persisted (non-session) environment on Windows.
#: Names must match ``winreg`` attribute names — ``HKCU``/``HKLM`` are aliases used
#: by the docs, not attributes of the module.
_REGISTRY_LOCATIONS = (
    ("HKEY_CURRENT_USER", "Environment"),
    ("HKEY_LOCAL_MACHINE",
     r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
)


def _registry_env(names) -> dict:
    """Read ``names`` from the Windows registry; ``{}`` everywhere else.

    Many users set a key in "系统属性 → 环境变量" and then launch the GUI from a
    shell that started before the change, so ``os.environ`` is stale. Reading the
    registry on demand (only when the UI asks) closes that gap without paying the
    cost on every poll, and without ever writing anything back.
    """
    if sys.platform != "win32":
        return {}
    # Windows env names are case-insensitive, so ``PATH`` must still match the
    # registry's ``Path``; the declared spelling is what we hand back.
    wanted = {str(name).casefold(): str(name) for name in names if name}
    if not wanted:
        return {}
    try:
        import winreg  # noqa: PLC0415 - Windows only, imported lazily
    except ImportError:  # pragma: no cover - non-Windows interpreter
        return {}

    found: dict = {}
    for hive_name, subkey in _REGISTRY_LOCATIONS:
        hive = getattr(winreg, hive_name, None)
        if hive is None:
            continue
        try:
            with winreg.OpenKey(hive, subkey) as key:
                for index in range(winreg.QueryInfoKey(key)[1]):
                    try:
                        name, value, _kind = winreg.EnumValue(key, index)
                    except OSError:  # pragma: no cover - key changed under us
                        continue
                    if isinstance(value, str) and value.strip():
                        declared = wanted.get(name.casefold())
                        if declared is not None:
                            found.setdefault(declared, value)
        except OSError:
            continue
    return found


def _refresh_env(app: web.Application, names) -> list:
    """Fill *empty* ``os.environ`` entries from the registry; never overwrite.

    A value the process already holds wins unconditionally — the user may have
    launched ``litman`` with a temporary override, and silently replacing it
    would be both surprising and a security smell. Nothing is logged: the values
    are secret by definition. Returns the names that were actually filled, so the
    response can tell "found in the registry" apart from "already set".
    """
    applied: list = []
    if not names:
        return applied
    reader = app[ENV_REFRESHER]
    if not callable(reader):
        return applied
    try:
        values = reader(names)
    except Exception:  # noqa: BLE001 - registry trouble must not break the list
        return applied
    if not isinstance(values, dict):
        return applied
    for name, value in values.items():
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        if not value.strip():
            continue
        if (os.environ.get(name) or "").strip():
            continue  # explicit process value always wins
        os.environ[name] = value
        applied.append(name)
    return applied


def _resolve_job_id(database, raw) -> int | None:
    if raw in (None, "", "latest"):
        return database.get_latest_job_id()
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _bib_of(raw) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _validation_for(database, library_id: str, work_id) -> dict | None:
    """Best-effort dual-gate evidence, or ``None`` when the pair never ran."""
    if work_id is None:
        return None
    links = [row for row in database.list_work_files(work_id=work_id, library_id=library_id)]
    if not links:
        return None

    tech = None
    sha = next((row["sha256"] for row in links if row.get("sha256")), None)
    if sha:
        row = database._conn.execute(
            "SELECT status, page_count, has_text_layer, is_image_scan, anomalies_json,"
            " checked_at FROM validation_cache WHERE sha256 = ?"
            " ORDER BY checked_at DESC LIMIT 1", (sha,)).fetchone()
        if row is not None:
            try:
                anomalies = json.loads(row["anomalies_json"])
            except (TypeError, ValueError):
                anomalies = []
            tech = {
                "status": row["status"],
                "page_count": row["page_count"],
                "has_text_layer": bool(row["has_text_layer"]),
                "is_image_scan": bool(row["is_image_scan"]),
                "anomalies": list(anomalies or []),
                "sha256": sha,
                "checked_at": row["checked_at"],
            }

    identity = None
    evidence = database.list_identity_evidence(work_id)
    if evidence:
        latest = evidence[-1]
        fields = (latest.get("evidence") or {}).get("fields") or {}
        identity = {
            "method": latest.get("method"),
            "title_similarity": fields.get("title_similarity"),
            "author_family_found": fields.get("author_family_found"),
            "year_found": fields.get("year_found"),
            "created_at": latest.get("created_at"),
        }

    if tech is None and identity is None:
        return None
    return {"tech": tech, "identity": identity}


def _item_matches(item: dict, state: str) -> bool:
    if state == "all":
        return True
    if state == "attention":
        return (item["state"] == "FAILED" or item["stage"] in ATTENTION_STAGES
                or item["error_code"] == "E_SINGLE_PAGE_PREVIEW")
    if state == "SINGLE_PAGE_PREVIEW":
        return (item["error_code"] == "E_SINGLE_PAGE_PREVIEW"
                or item["stage"] == "SINGLE_PAGE_PREVIEW")
    return item["state"] == state or item["stage"] == state


# --------------------------------------------------------------------------- #
# handlers: jobs / review / reports
# --------------------------------------------------------------------------- #


def _jobs_payload(root_key: Path, limit: int) -> tuple:
    """Sync body of :func:`_jobs` — one DB open per call, on a worker thread."""
    try:
        with db_access.short_db(root_key) as database:
            rows = database._conn.execute(
                "SELECT id, library_id, kind, stage, state, updated_at FROM jobs"
                " ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            jobs = []
            for row in rows:
                summary = database.get_job_summary(int(row["id"]))
                jobs.append({
                    "id": row["id"], "library_id": row["library_id"], "kind": row["kind"],
                    "stage": row["stage"], "state": row["state"],
                    "updated_at": row["updated_at"], "total": summary["total"],
                    "by_state": summary["by_state"],
                })
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}
    return 200, {"ok": True, "jobs": jobs}


async def _jobs(request: web.Request) -> web.Response:
    try:
        limit = max(1, min(200, int(request.query.get("limit") or 20)))
    except ValueError:
        limit = 20
    status, body = await asyncio.to_thread(_jobs_payload, request.app[ROOT], limit)
    return _json(body, status)


def _review_payload(root_key: Path, state: str, job_id_raw) -> tuple:
    """Sync body of :func:`_review_items`.

    Stats the library's archived files for every unresolved item, so it belongs
    on a worker thread: on a 15k-file library it blocked the loop for seconds.
    """
    try:
        with db_access.short_db(root_key) as database:
            job_id = _resolve_job_id(database, job_id_raw)
            if job_id is None:
                return 404, {"ok": False, "error": "E_JOB_MISSING",
                             "detail": "no job has been created yet"}
            job = database._conn.execute(
                "SELECT id, library_id, kind, stage, state FROM jobs WHERE id = ?",
                (job_id,)).fetchone()
            if job is None:
                return 404, {"ok": False, "error": "E_JOB_MISSING", "detail": str(job_id)}

            library_id = job["library_id"]
            library = database.get_library(library_id)
            root = Path(library["root_path"]) if library else None
            links = {}
            for link in database.list_work_files(library_id=library_id):
                links.setdefault(link["work_id"], []).append(link)

            by_state: dict = {}
            by_stage: dict = {}
            items = []
            for row in database.list_unresolved_job_items(job_id=job_id):
                bib = _bib_of(row.get("bib_json"))
                work_links = links.get(row.get("work_id"), [])
                archived = None
                for link in work_links:
                    if root is not None and (root / link["rel_path"]).is_file():
                        archived = link["rel_path"]
                        break
                by_state[row["state"]] = by_state.get(row["state"], 0) + 1
                by_stage[row["stage"]] = by_stage.get(row["stage"], 0) + 1
                items.append({
                    "job_item_id": row["job_item_id"],
                    "doi": row.get("doi"),
                    "stage": row["stage"],
                    "state": row["state"],
                    "source": row.get("source"),
                    "error_code": row.get("error_code"),
                    "title": row.get("title"),
                    "first_author_family": row.get("first_author_family"),
                    "year": bib.get("year"),
                    "journal": bib.get("journal"),
                    "archived_rel_path": archived,
                    "validation": _validation_for(database, library_id,
                                                  row.get("work_id")),
                })
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}

    filtered = [item for item in items if _item_matches(item, state)]
    return 200, {
        "ok": True,
        "job_id": job_id,
        "library_id": library_id,
        "job": {"kind": job["kind"], "stage": job["stage"], "state": job["state"]},
        "state": state,
        "counts": {"total": len(items), "by_state": by_state, "by_stage": by_stage,
                   "shown": len(filtered)},
        "items": filtered,
    }


async def _review_items(request: web.Request) -> web.Response:
    state = (request.query.get("state") or "all").strip()
    if state not in REVIEW_STATES:
        return _json({"ok": False, "error": "E_REVIEW_STATE", "detail": state}, 400)
    status, body = await asyncio.to_thread(
        _review_payload, request.app[ROOT], state, request.query.get("job_id"))
    return _json(body, status)


def _report_target(root: Path, job_id: int, fmt: str, output_path) -> Path:
    if output_path:
        target = Path(str(output_path)).expanduser()
        if not target.is_absolute():
            raise PortableError("E_OUTPUT_PATH", "output_path must be absolute")
        resolved = target.resolve()
        if resolved != root and root not in resolved.parents:
            raise PortableError("E_OUTPUT_PATH",
                                "output_path must stay inside the portable root")
        return resolved
    if fmt == "doi":
        return root / "reports" / ("job-%d-dois" % job_id)
    suffix = "json" if fmt in ("json", "unresolved") else fmt
    return root / "reports" / ("job-%d-%s.%s" % (job_id, fmt, suffix))


def _reports_export_payload(root_key: Path, fmt: str, payload: dict) -> tuple:
    """Sync body of :func:`_reports_export` — writes a report file."""
    try:
        with db_access.short_db(root_key) as database:
            job_id = _resolve_job_id(database, payload.get("job_id"))
            if job_id is None:
                return 404, {"ok": False, "error": "E_JOB_MISSING",
                             "detail": "no job has been created yet"}
            if database._conn.execute("SELECT 1 FROM jobs WHERE id = ?",
                                      (job_id,)).fetchone() is None:
                return 404, {"ok": False, "error": "E_JOB_MISSING", "detail": str(job_id)}
            try:
                target = _report_target(root_key, job_id, fmt, payload.get("output_path"))
            except PortableError as exc:
                return 400, {"ok": False, "error": exc.code, "detail": exc.detail}
            try:
                if fmt == "unresolved":
                    result = export_unresolved_manifest(database, job_id, target)
                elif fmt == "doi":
                    result = export_doi_lists(database, job_id, target)
                else:
                    result = export_job_report(database, job_id, fmt=fmt, output_path=target)
            except (OSError, ValueError, KeyError) as exc:
                return 500, {"ok": False, "error": "E_REPORT_FAILED",
                             "detail": "%s: %s" % (type(exc).__name__, exc)}
    except DatabaseError as exc:
        return _db_status(exc), {"ok": False, "error": exc.code, "detail": exc.detail,
                                 "busy": exc.code == "E_DB_LOCKED"}

    body = {"ok": True, "format": fmt, "job_id": job_id}
    body.update({key: value for key, value in result.items() if key != "job_id"})
    return 200, body


async def _reports_export(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    fmt = str(payload.get("format") or "").strip().casefold()
    if fmt not in REPORT_FORMATS:
        return _json({"ok": False, "error": "E_REPORT_FORMAT", "detail": fmt}, 400)
    status, body = await asyncio.to_thread(
        _reports_export_payload, request.app[ROOT], fmt, payload)
    return _json(body, status)


async def _reports_open_dir(request: web.Request) -> web.Response:
    root_key: Path = request.app[ROOT]
    directory = root_key / "reports"
    directory.mkdir(parents=True, exist_ok=True)
    opener: Callable[[str], None] = request.app[OPENER]
    try:
        opener(str(directory))
    except (OSError, RuntimeError) as exc:
        return _json({"ok": False, "error": "E_OPEN_DIR", "detail": str(exc),
                      "path": str(directory)}, 500)
    return _json({"ok": True, "path": str(directory)})


# --------------------------------------------------------------------------- #
# handlers: sources / runtime settings
# --------------------------------------------------------------------------- #


def _runtime_view(config: PortableConfig) -> dict:
    proxy, had_credentials = _sanitize_proxy(config.proxy_url)
    return {
        "workflow_mode": config.workflow_mode,
        "proxy_url": proxy,
        "proxy_has_credentials": had_credentials,
        "prefetch_concurrency": config.prefetch_concurrency,
        "prefetch_min": PREFETCH_MIN,
        "prefetch_max": PREFETCH_MAX,
        "temp_max_bytes": config.temp_max_bytes,
    }


def _paths_and_config(root: Path):
    paths = init_portable_root(root)
    config = load_config(paths)
    return paths, config


def _truthy(raw) -> bool:
    return str(raw or "").strip().casefold() in ("1", "true", "yes", "on")


def _declared_env_names(entries) -> list:
    names, seen = [], set()
    for entry in entries:
        for name in list(entry.get("required_env") or []) + list(entry.get("optional_env") or []):
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    return names


def _sources_payload(app: web.Application, root_key: Path, refresh: bool) -> tuple:
    """Sync body of :func:`_sources` — reads the config file and the registry."""
    try:
        paths, config = _paths_and_config(root_key)
    except PortableError as exc:
        return 500, {"ok": False, "error": exc.code, "detail": exc.detail}

    entries = source_registry.list_sources(paths, config)
    refreshed_env: list = []
    if refresh:
        # Two passes on purpose: the first tells us which names matter, the second
        # recomputes ``missing_env`` after the refresh. Only the explicit refresh
        # pays for this, so the default poll stays a single cheap listing.
        names = _declared_env_names(entries)
        refreshed_env = _refresh_env(app, names)
        entries = source_registry.list_sources(paths, config)

    sources = []
    for entry in entries:
        item = dict(entry)
        item["env"] = _env_diagnostics(entry)
        item["plugin_path"] = entry.get("file_path") or ""
        item.pop("file_path", None)
        sources.append(item)
    return 200, {
        "ok": True,
        "sources": sources,
        "last_resort": list(LAST_RESORT_SOURCES),
        "runtime": _runtime_view(config),
        "config_path": str(paths.settings),
        "env_refreshed": bool(refreshed_env),
        "env_refreshed_names": refreshed_env,
    }


async def _sources(request: web.Request) -> web.Response:
    status, body = await asyncio.to_thread(
        _sources_payload, request.app, request.app[ROOT],
        _truthy(request.query.get("refresh_env")))
    return _json(body, status)


def _source_toggle_payload(app: web.Application, root_key: Path, name: str,
                           enabled: bool, acknowledge_risk: bool = False) -> tuple:
    """Sync body of :func:`_source_toggle` — rewrites ``settings.json``."""
    try:
        paths, config = _paths_and_config(root_key)
    except PortableError as exc:
        return 500, {"ok": False, "error": exc.code, "detail": exc.detail}

    new_config, result = source_registry.set_source_enabled(
        paths, config, name, enabled, acknowledge_risk=acknowledge_risk)
    if not result.get("ok"):
        return 400, result
    _propagate(app, new_config)
    return 200, {"ok": True, "source": result, "runtime": _runtime_view(new_config)}


async def _source_toggle(request: web.Request) -> web.Response:
    payload = await _read_json(request)
    name = str(payload.get("name") or "").strip()
    if not name:
        return _json({"ok": False, "error": "E_SOURCE_UNKNOWN", "detail": "name required"}, 400)
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        return _json({"ok": False, "error": "E_SOURCE_FLAG", "detail": "enabled must be bool"},
                     400)
    # 打开影子库开关必须先确认风险告知（ADR-0005）；缺省即 False，与服务端同一道闸门。
    acknowledge_risk = payload.get("acknowledge_risk") is True
    status, body = await asyncio.to_thread(
        _source_toggle_payload, request.app, request.app[ROOT], name, enabled,
        acknowledge_risk)
    return _json(body, status)


def _sensitive_keys(payload) -> list:
    hits = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(key, str) and SENSITIVE_KEY.search(key):
                hits.append(str(key))
            else:
                hits.extend(_sensitive_keys(value))
    elif isinstance(payload, list):
        for value in payload:
            hits.extend(_sensitive_keys(value))
    return hits


def _propagate(app: web.Application, config: PortableConfig) -> None:
    hook = app[CONFIG_HOOK]
    if callable(hook):
        hook(config)


async def _runtime_patch(request: web.Request) -> web.Response:
    try:
        payload = await _read_json(request)
    except web.HTTPBadRequest:
        return _json({"ok": False, "error": "E_BAD_JSON"}, 400)
    if not payload:
        return _json({"ok": False, "error": "E_BAD_JSON"}, 400)

    # Secrets are refused *before* the whitelist check so the error names the
    # real problem instead of "unknown field api_key".
    secrets = _sensitive_keys(payload)
    if secrets:
        return _json({"ok": False, "error": "E_SECRET_FIELD",
                      "detail": ", ".join(sorted(set(secrets)))}, 400)
    unknown = [key for key in payload if key not in RUNTIME_KEYS]
    if unknown:
        return _json({"ok": False, "error": "E_UNKNOWN_FIELD",
                      "detail": ", ".join(sorted(unknown))}, 400)

    root_key: Path = request.app[ROOT]
    try:
        paths, config = _paths_and_config(root_key)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 500)

    for key, value in payload.items():
        setattr(config, key, value)
    try:
        config.validate()
        save_config(paths, config)
    except PortableError as exc:
        return _json({"ok": False, "error": exc.code, "detail": exc.detail}, 400)

    _propagate(request.app, config)
    return _json({"ok": True, "runtime": _runtime_view(config)})


def add_routes(app: web.Application, portable_root: Path | str, *,
               opener: Callable[[str], None] | None = None,
               on_config: Callable[[PortableConfig], None] | None = None,
               env_refresher: Callable[[list], dict] | None = None) -> None:
    """Mount the review/report/source endpoints.

    ``opener``, ``on_config`` and ``env_refresher`` are injected so offline tests
    never launch a file manager, the pipeline manager still sees a saved config,
    and ``refresh_env`` never reads the real registry.
    """
    app[ROOT] = Path(portable_root).expanduser().resolve()
    app[OPENER] = opener or default_opener
    app[CONFIG_HOOK] = on_config
    app[ENV_REFRESHER] = env_refresher or _registry_env
    router = app.router
    router.add_get("/api/jobs", _jobs)
    router.add_get("/api/review/items", _review_items)
    router.add_post("/api/reports/export", _reports_export)
    router.add_post("/api/reports/open-dir", _reports_open_dir)
    router.add_get("/api/sources", _sources)
    router.add_post("/api/sources/toggle", _source_toggle)
    router.add_patch("/api/settings/runtime", _runtime_patch)


__all__ = ["add_routes"]
