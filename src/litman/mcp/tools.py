"""The seventeen tools a stdio MCP server exposes for LiteratureManager.

Two rules shape this file more than any feature:

1. **Reads never queue behind a writer.** Every read-only tool goes through
   :func:`litman.server.db_access.short_readonly_db`, so browsing works while an
   adoption scan or an archive job owns the write lock. Writes go through
   ``short_db`` and surface a lock as ``E_DB_BUSY`` instead of hanging an agent.
2. **Nothing destructive is reachable.** There is no ``apply``, no ``delete``, no
   ``scihub`` tool: ADR-0003 keeps plan execution behind a human approval in the
   desktop app, and ADR-0005 keeps the shadow-library fallback out of every
   automated surface: it sits behind ``enable_shadow_library_fallback`` (off by
   default), only a human turns it on after the risk notice, and it is never
   fetched here. Archiving always runs
   through :func:`litman.archive.archive_verified` via the real import entry
   points, which is the *only* writer of ``SUCCESS``.

The last two tools (``litman_get_adjudication_batch`` /
``litman_submit_adjudication``) are the V3.5 Wave 24 replacement for the retired
``DOFE_LLM_CMD`` subprocess: the script writes a batch, the sidebar agent reads
it here, and every verdict it returns still has to pass the ADR-0002 gates
server-side — an agent cannot write a DOI into the library by fiat.

Wave 54 adds three search-loop tools: ``litman_get_search_brief`` (read the
``search_brief.json`` written by the panoramic prompt endpoint),
``litman_search_academic`` (L1-only multi-source quick search, hard cap 50) and
``litman_submit_search_result`` (submit AI candidates for mandatory server-side
verification into a discovery session and write the session id back onto the
brief). None of them reads or writes Zotero, and the shadow-library fallback is
never part of the source list.

A tool is a plain function ``(ctx, params) -> dict``; every failure is a
:class:`ToolError` carrying a stable code, which the server turns into an MCP
``isError`` result instead of a crashed process.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from ..db.database import DB_FILENAME, EXTERNAL_ID_NAMESPACES, WORK_KEY_PREFIXES, is_work_key
from ..portable import LAST_RESORT_SOURCES, PortableConfig, init_portable_root, load_config

#: A single MCP call is an agent turn, not a bulk job. 50 keeps a 15k-work
#: library from being pasted into a model's context in one shot.
MAX_SEARCH_LIMIT = 50
DEFAULT_SEARCH_LIMIT = 20
MAX_LOCATE_LIMIT = 20
DEFAULT_LOCATE_LIMIT = 10
MAX_OA_DOIS = 50
MAX_PUSH_WORKS = 50
MAX_UNRESOLVED_PAGE = 100


class ToolError(RuntimeError):
    """A tool refused or failed for a reason an agent can act on."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------- #
# tiny helpers
# --------------------------------------------------------------------------- #


def _text(value) -> str:
    return str(value or "").strip()


def _json_obj(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _int_param(params: dict, key: str, default: int, *, low: int, high: int) -> int:
    raw = params.get(key)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ToolError("E_PARAM", "%s must be an integer" % key) from None
    return max(low, min(high, value))


@contextmanager
def _db(portable_root: Path, *, readonly: bool):
    """One short connection; a busy writer becomes ``E_DB_BUSY``, never a hang.

    **Read-only tools must not fight a cross-process writer.** ``short_readonly_db``
    only takes its ``mode=ro`` path when *this* process has raised a busy flag; an
    MCP server is a separate ``litman-cli.exe mcp`` child, so while the desktop app
    runs an adoption scan the flag is invisible here and the helper fell back to
    ``short_db`` — every read then failed with ``E_DB_BUSY`` even though SQLite can
    serve them. When the database file exists we therefore open
    :class:`db_access._ReadOnlyDatabase` directly: ``mode=ro``, no ``.litman.lock``,
    so browsing and ``locate_pdf`` keep working next to a live scan.

    Writes never take this path: ``readonly=False`` still goes through ``short_db``
    and the single-writer lock stays absolute.
    """
    from ..db import DatabaseError
    from ..server import db_access

    if readonly and (Path(portable_root) / "data" / DB_FILENAME).is_file():
        database = None
        try:
            database = db_access._ReadOnlyDatabase(portable_root)
        except DatabaseError:
            database = None
        if database is not None:
            try:
                yield database
            finally:
                database.close()
            return

    context = (db_access.short_readonly_db(portable_root) if readonly
               else db_access.short_db(portable_root))
    try:
        with context as database:
            yield database
    except DatabaseError as exc:
        code = "E_DB_BUSY" if exc.code == "E_DB_LOCKED" else exc.code
        raise ToolError(code, exc.detail or str(exc)) from None


def _library_or_fail(database, library_id: str) -> dict:
    library = database.get_library(library_id)
    if library is None:
        raise ToolError("E_LIBRARY_MISSING", library_id)
    return library


def _library_roots(database) -> list:
    rows = database._conn.execute(
        "SELECT root_path FROM libraries ORDER BY id").fetchall()
    return [str(row[0]) for row in rows if _text(row[0])]


def work_key_of(doi, external_ids: dict, fingerprint=None) -> str | None:
    """The identity the database itself uses, in the database's own order."""
    text = _text(doi)
    if text and not is_work_key(text):
        return text.casefold()
    external = external_ids or {}
    for column, namespace in EXTERNAL_ID_NAMESPACES.items():
        value = _text(external.get(column))
        if value:
            return "%s:%s" % (namespace, value)
    key = _text(fingerprint)
    return key or None


def _work_key_sql(work_key: str) -> tuple[str, list]:
    """``WHERE`` fragment for ``fp:`` / ``cstr:`` / ``cnki:`` / ``wanfang:`` / ``vip:``."""
    key = _text(work_key)
    lowered = key.casefold()
    if not lowered.startswith(WORK_KEY_PREFIXES):
        raise ToolError("E_WORK_KEY", "%s is not a namespaced work key" % key)
    if lowered.startswith("fp:"):
        return "w.fingerprint = ?", [lowered[3:]]
    namespace, _, value = lowered.partition(":")
    column = {"cstr": "cstr", "cnki": "cnki_id", "wanfang": "wanfang_id",
              "vip": "vip_id"}.get(namespace)
    if column is None:
        raise ToolError("E_WORK_KEY", namespace)
    return ("json_valid(w.external_ids_json) AND"
            " json_extract(w.external_ids_json, '$.%s') = ?" % column, [value])


# --------------------------------------------------------------------------- #
# context
# --------------------------------------------------------------------------- #


@dataclass
class ToolContext:
    """Everything a tool needs, in one injectable object.

    ``zotero_service`` and ``oa_runner`` exist so the whole suite runs offline:
    a test hands in a fake Zotero and a fake download runner, and no probe,
    socket, popen or Zotero install is ever touched.
    """

    portable_root: Path
    config: PortableConfig | None = None
    zotero_service: Any | None = None
    oa_runner: Callable[[Any, dict], dict] | None = None
    #: Wave 54：检索/验真的 HTTP 注入点，让整条 MCP 检索链路可离线测试。
    http_get: Any | None = None
    http_get_json: Any | None = None

    def __post_init__(self) -> None:
        self.portable_root = Path(self.portable_root).expanduser().resolve()

    def load_config(self) -> PortableConfig:
        if self.config is not None:
            return self.config
        try:
            return load_config(init_portable_root(self.portable_root))
        except Exception:  # noqa: BLE001 - a broken settings file must not block tools
            return PortableConfig()

    def zotero(self):
        if self.zotero_service is not None:
            return self.zotero_service
        from ..integrations.zotero import ZoteroService

        return ZoteroService(self.portable_root, self.load_config())


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    input_schema: dict
    handler: Callable[[ToolContext, dict], dict]
    readonly: bool

    def describe(self) -> dict:
        return {"name": self.name,
                "title": self.title,
                "description": self.description,
                "inputSchema": self.input_schema,
                "annotations": {"readOnlyHint": bool(self.readonly),
                                "destructiveHint": False,
                                "openWorldHint": False}}


def _schema(properties: dict | None = None, required: list | None = None) -> dict:
    schema = {"type": "object", "properties": properties or {},
              "additionalProperties": False}
    if required:
        schema["required"] = list(required)
    return schema


# --------------------------------------------------------------------------- #
# 1. libraries
# --------------------------------------------------------------------------- #


def list_libraries(ctx: ToolContext, params: dict) -> dict:
    with _db(ctx.portable_root, readonly=True) as database:
        libraries = database.list_libraries()
        rows = []
        for library in libraries:
            library_id = library["id"]
            work_count = database._conn.execute(
                "SELECT COUNT(DISTINCT work_id) AS n FROM work_files"
                " WHERE library_id = ?", (library_id,)).fetchone()["n"]
            file_count = database._conn.execute(
                "SELECT COUNT(*) AS n FROM work_files WHERE library_id = ?",
                (library_id,)).fetchone()["n"]
            rows.append({"id": library_id, "name": library.get("name"),
                         "root_path": library.get("root_path"),
                         "work_count": int(work_count or 0),
                         "file_count": int(file_count or 0)})
    return {"ok": True, "count": len(rows), "libraries": rows}


# --------------------------------------------------------------------------- #
# 2. search
# --------------------------------------------------------------------------- #


def _compact_work(entry: dict, root: Path) -> dict:
    files = entry.get("files") or []
    pdf_paths = [str(root / str(item.get("rel_path") or ""))
                 for item in files if item.get("exists")]
    return {
        "work_id": entry.get("work_id"),
        "doi": entry.get("doi"),
        "work_key": work_key_of(entry.get("doi"), entry.get("external_ids") or {},
                                entry.get("fingerprint")),
        "title": entry.get("title"),
        "authors": list(entry.get("authors") or []),
        "year": entry.get("year"),
        "venue": entry.get("journal") or "",
        "language": entry.get("language") or "",
        "abstract": entry.get("abstract") or "",
        "external_ids": entry.get("external_ids") or {},
        "has_pdf": bool(pdf_paths),
        "pdf_paths": pdf_paths,
    }


def _fallback_search(root: Path, library_id: str, query: str,
                     limit: int, offset: int) -> dict | None:
    """LIKE-only search used when the GUI module cannot be imported.

    Deliberately simple: it exists so the MCP server keeps working in a stripped
    interpreter, never as a replacement for the FTS5/trigram path.
    """
    with _db(root, readonly=True) as database:
        library = database.get_library(library_id)
        if library is None:
            return None
        needle = "%" + query.replace("\\", "\\\\").replace("%", "\\%") \
            .replace("_", "\\_").lower() + "%"
        rows = database._conn.execute(
            "SELECT id FROM works WHERE LOWER(COALESCE(doi,'')) LIKE ? ESCAPE '\\'"
            " OR LOWER(COALESCE(title,'')) LIKE ? ESCAPE '\\'"
            " OR LOWER(COALESCE(first_author_family,'')) LIKE ? ESCAPE '\\'"
            " OR LOWER(COALESCE(abstract,'')) LIKE ? ESCAPE '\\'"
            " ORDER BY LOWER(COALESCE(title,'')), id LIMIT ? OFFSET ?",
            (needle, needle, needle, needle, limit, offset)).fetchall()
        picked = [int(row["id"]) for row in rows]
        library_root = Path(library["root_path"])
        items = []
        for work_id in picked:
            entry = _work_entry(database, work_id, library_id, library_root)
            if entry is not None:
                items.append(_compact_work(entry, library_root))
        total = database._conn.execute(
            "SELECT COUNT(*) AS n FROM works WHERE LOWER(COALESCE(doi,'')) LIKE ? ESCAPE '\\'"
            " OR LOWER(COALESCE(title,'')) LIKE ? ESCAPE '\\'"
            " OR LOWER(COALESCE(first_author_family,'')) LIKE ? ESCAPE '\\'"
            " OR LOWER(COALESCE(abstract,'')) LIKE ? ESCAPE '\\'",
            (needle, needle, needle, needle)).fetchone()["n"]
    return {"ok": True, "library": library, "total": int(total or 0),
            "counts": {"works": int(total or 0), "files": None, "missing": None},
            "items": items}


def _work_entry(database, work_id: int, library_id: str, root: Path) -> dict | None:
    row = database._conn.execute(
        "SELECT id, doi, title, first_author_family, kind, bib_json, abstract,"
        " language, fingerprint, external_ids_json FROM works WHERE id = ?",
        (work_id,)).fetchone()
    if row is None:
        return None
    bib = _json_obj(row["bib_json"])
    files = []
    for link in database._conn.execute(
            "SELECT f.id AS file_id, f.rel_path, f.size_bytes, f.sha256,"
            " f.tech_state, wf.is_primary FROM work_files wf"
            " JOIN files f ON f.id = wf.file_id"
            " WHERE wf.work_id = ? AND wf.library_id = ?"
            " ORDER BY wf.is_primary DESC, wf.id", (work_id, library_id)).fetchall():
        target = root / str(link["rel_path"] or "")
        try:
            exists = target.is_file()
            size = target.stat().st_size
        except OSError:
            exists, size = False, link["size_bytes"]
        files.append({"file_id": link["file_id"], "rel_path": link["rel_path"],
                      "exists": exists, "size_bytes": size,
                      "sha256": link["sha256"], "is_primary": bool(link["is_primary"]),
                      "validation_status": link["tech_state"]})
    return {"work_id": work_id, "doi": row["doi"], "title": row["title"],
            "first_author_family": row["first_author_family"], "kind": row["kind"],
            "year": bib.get("year"), "journal": bib.get("journal"),
            "authors": list(bib.get("authors") or []),
            "external_ids": _json_obj(row["external_ids_json"]),
            "abstract": row["abstract"] or "", "language": row["language"] or "",
            "fingerprint": row["fingerprint"] or "", "files": files}


def search_works(ctx: ToolContext, params: dict) -> dict:
    query = _text(params.get("query"))
    if not query:
        raise ToolError("E_QUERY_REQUIRED", "query is required")
    limit = _int_param(params, "limit", DEFAULT_SEARCH_LIMIT, low=1, high=MAX_SEARCH_LIMIT)
    offset = _int_param(params, "offset", 0, low=0, high=10_000_000)
    library_id = _text(params.get("library_id"))

    with _db(ctx.portable_root, readonly=True) as database:
        libraries = database.list_libraries()
    if library_id:
        libraries = [item for item in libraries if item["id"] == library_id]
        if not libraries:
            raise ToolError("E_LIBRARY_MISSING", library_id)

    try:
        from ..server.library_browse_api import _works_payload as gui_search
    except Exception:  # noqa: BLE001 - stripped interpreter keeps the tool working
        gui_search = None

    items: list = []
    total = 0
    searched: list = []
    for library in libraries:
        root = Path(library["root_path"])
        payload = None
        if gui_search is not None:
            try:
                payload = gui_search(ctx.portable_root, library["id"], query, "all",
                                     limit + offset, 0)
            except Exception:  # noqa: BLE001
                # The GUI helper opens its own connection and falls back to
                # ``short_db`` when *its* process has no busy flag — which is
                # exactly the cross-process case. A held ``.litman.lock`` must
                # demote to the plain-LIKE read below, never to an error.
                payload = None
        if payload is None:
            payload = _fallback_search(ctx.portable_root, library["id"], query,
                                       limit + offset, 0)
        if payload is None:
            continue
        searched.append(library["id"])
        total += int(payload.get("total") or 0)
        for entry in payload.get("items") or []:
            items.append(_compact_work(entry, root))

    # One stable order across libraries: author, year, title (the GUI's own order).
    items.sort(key=lambda item: (str(item.get("authors") or "").casefold(),
                                 item.get("year") or 0,
                                 str(item.get("title") or "").casefold()))
    page = items[offset:offset + limit]
    return {"ok": True, "query": query, "total": total,
            "searched_libraries": searched, "count": len(page),
            "limit": limit, "offset": offset, "items": page}


# --------------------------------------------------------------------------- #
# 3. locate_pdf — the one an agent uses to actually read a paper
# --------------------------------------------------------------------------- #


_LOCATE_SQL = (
    "SELECT w.id AS work_id, w.doi, w.title, w.first_author_family, w.bib_json,"
    " w.abstract, w.language, w.external_ids_json, w.fingerprint,"
    " wf.library_id, l.name AS library_name, l.root_path,"
    " f.rel_path, f.size_bytes AS file_size"
    " FROM works w"
    " LEFT JOIN work_files wf ON wf.work_id = w.id"
    " LEFT JOIN files f ON f.id = wf.file_id"
    " LEFT JOIN libraries l ON l.id = wf.library_id")


def _locate_rows(database, where: str, args: list, library_id: str | None) -> list:
    sql = _LOCATE_SQL
    conditions = [where]
    params = list(args)
    if library_id:
        conditions.append("wf.library_id = ?")
        params.append(library_id)
    return database._conn.execute(
        sql + " WHERE " + " AND ".join(conditions) + " ORDER BY w.id",
        params).fetchall()


def locate_pdf(ctx: ToolContext, params: dict) -> dict:
    doi = _text(params.get("doi"))
    work_key = _text(params.get("work_key"))
    work_id_raw = params.get("work_id")
    title = _text(params.get("title"))
    library_id = _text(params.get("library_id")) or None
    limit = _int_param(params, "limit", DEFAULT_LOCATE_LIMIT, low=1, high=MAX_LOCATE_LIMIT)

    if doi.startswith("https://doi.org/"):
        doi = doi[len("https://doi.org/"):]
    if doi.startswith("doi:"):
        doi = doi[len("doi:"):]
    if not any((doi, work_key, work_id_raw not in (None, ""), title)):
        raise ToolError("E_IDENTITY_REQUIRED",
                        "give one of doi / work_key / work_id / title")

    work_id = None
    if work_id_raw not in (None, ""):
        try:
            work_id = int(work_id_raw)
        except (TypeError, ValueError):
            raise ToolError("E_PARAM", "work_id must be an integer") from None

    with _db(ctx.portable_root, readonly=True) as database:
        if library_id is not None:
            _library_or_fail(database, library_id)

        if work_id is not None:
            rows = _locate_rows(database, "w.id = ?", [work_id], library_id)
        elif work_key:
            clause, args = _work_key_sql(work_key)
            rows = _locate_rows(database, clause, args, library_id)
        elif doi:
            rows = _locate_rows(database, "LOWER(COALESCE(w.doi,'')) = ?",
                                [doi.casefold()], library_id)
        else:
            rows = _locate_rows(database, "LOWER(COALESCE(w.title,'')) LIKE ? ESCAPE '\\'",
                                ["%" + title.replace("\\", "\\\\").replace("%", "\\%")
                                 .replace("_", "\\_").lower() + "%"], library_id)
            if not rows:
                terms = [part for part in title.split() if part]
                if len(terms) > 1:
                    clause = " AND ".join(
                        "LOWER(COALESCE(w.title,'')) LIKE ? ESCAPE '\\'" for _ in terms)
                    args = ["%" + term.replace("\\", "\\\\").replace("%", "\\%")
                            .replace("_", "\\_").lower() + "%" for term in terms]
                    rows = _locate_rows(database, clause, args, library_id)

    grouped: dict = {}
    order: list = []
    for row in rows:
        key = row["work_id"]
        entry = grouped.get(key)
        if entry is None:
            bib = _json_obj(row["bib_json"])
            entry = {
                "work_id": key,
                "library_id": row["library_id"],
                "library_name": row["library_name"],
                "doi": row["doi"],
                "work_key": work_key_of(row["doi"], _json_obj(row["external_ids_json"]),
                                        row["fingerprint"]),
                "title": row["title"],
                "authors": list(bib.get("authors") or []),
                "year": bib.get("year"),
                "venue": bib.get("journal") or "",
                "abstract": row["abstract"] or "",
                "language": row["language"] or "",
                "pdf_path": "",
                "exists": False,
                "size_bytes": None,
                "_root": row["root_path"],
            }
            grouped[key] = entry
            order.append(key)
        rel = _text(row["rel_path"])
        if rel and not entry["exists"]:
            root = Path(entry["_root"]) if entry["_root"] else None
            if root is not None:
                candidate = root / rel
                try:
                    size = candidate.stat().st_size
                    exists = candidate.is_file()
                except OSError:
                    size, exists = None, False
                if exists:
                    entry["pdf_path"] = str(candidate)
                    entry["exists"] = True
                    entry["size_bytes"] = size
                elif not entry["pdf_path"]:
                    entry["pdf_path"] = str(candidate)
                    entry["size_bytes"] = row["file_size"]

    matches = []
    for key in order:
        entry = grouped[key]
        entry.pop("_root", None)
        matches.append(entry)
    # Papers with a real file first: an agent that asked for a PDF wants the ones
    # it can open, not an inventory of broken links.
    matches.sort(key=lambda item: (not item["exists"], item["work_id"]))
    matches = matches[:limit]
    return {"ok": True, "found": any(item["exists"] for item in matches),
            "count": len(matches), "query": {"doi": doi or None,
                                             "work_key": work_key or None,
                                             "work_id": work_id,
                                             "title": title or None},
            "matches": matches}


# --------------------------------------------------------------------------- #
# 4. single work
# --------------------------------------------------------------------------- #


def get_work(ctx: ToolContext, params: dict) -> dict:
    work_id_raw = params.get("work_id")
    doi = _text(params.get("doi"))
    library_id = _text(params.get("library_id")) or None
    if work_id_raw in (None, "") and not doi:
        raise ToolError("E_IDENTITY_REQUIRED", "give work_id or doi")
    work_id = None
    if work_id_raw not in (None, ""):
        try:
            work_id = int(work_id_raw)
        except (TypeError, ValueError):
            raise ToolError("E_PARAM", "work_id must be an integer") from None

    with _db(ctx.portable_root, readonly=True) as database:
        if work_id is None:
            row = database._conn.execute(
                "SELECT id FROM works WHERE LOWER(COALESCE(doi,'')) = ?",
                (doi.casefold(),)).fetchone()
            if row is None:
                return {"ok": True, "found": False, "work": None}
            work_id = int(row["id"])
        row = database._conn.execute(
            "SELECT id, doi, title, first_author_family, kind, bib_json, abstract,"
            " language, fingerprint, external_ids_json FROM works WHERE id = ?",
            (work_id,)).fetchone()
        if row is None:
            return {"ok": True, "found": False, "work": None}
        if library_id is not None:
            _library_or_fail(database, library_id)
        links = database._conn.execute(
            "SELECT wf.library_id, l.name AS library_name, l.root_path,"
            " f.id AS file_id, f.rel_path, f.size_bytes, f.sha256, f.tech_state,"
            " f.validator_version, wf.is_primary, wf.status"
            " FROM work_files wf JOIN files f ON f.id = wf.file_id"
            " LEFT JOIN libraries l ON l.id = wf.library_id"
            " WHERE wf.work_id = ?" + (" AND wf.library_id = ?" if library_id else "")
            + " ORDER BY wf.library_id, wf.is_primary DESC, wf.id",
            (work_id,) if not library_id else (work_id, library_id)).fetchall()
        key = work_key_of(row["doi"], _json_obj(row["external_ids_json"]),
                          row["fingerprint"])
        evidence = []
        if key:
            for item in database._conn.execute(
                    "SELECT job_id, stage, state, source, error_code FROM job_items"
                    " WHERE doi_key = ? ORDER BY job_id DESC LIMIT 20",
                    (key,)).fetchall():
                evidence.append(dict(item))

    bib = _json_obj(row["bib_json"])
    files = []
    for link in links:
        root = Path(link["root_path"]) if link["root_path"] else None
        path = (root / str(link["rel_path"] or "")) if root is not None else None
        try:
            exists = bool(path and path.is_file())
            size = path.stat().st_size if exists else link["size_bytes"]
        except OSError:
            exists, size = False, link["size_bytes"]
        files.append({"file_id": link["file_id"], "library_id": link["library_id"],
                      "library_name": link["library_name"],
                      "rel_path": link["rel_path"],
                      "absolute_path": str(path) if path is not None else "",
                      "exists": exists, "size_bytes": size,
                      "sha256": link["sha256"], "is_primary": bool(link["is_primary"]),
                      "tech_state": link["tech_state"],
                      "validator_version": link["validator_version"],
                      "link_status": link["status"]})
    work = {
        "work_id": work_id, "doi": row["doi"], "work_key": key,
        "title": row["title"], "first_author_family": row["first_author_family"],
        "authors": list(bib.get("authors") or []), "year": bib.get("year"),
        "venue": bib.get("journal") or "", "kind": row["kind"],
        "abstract": row["abstract"] or "", "language": row["language"] or "",
        "fingerprint": row["fingerprint"] or "",
        "external_ids": _json_obj(row["external_ids_json"]),
        "bib": bib, "files": files,
        "evidence": {"job_items": evidence,
                     "tech_states": sorted({str(item["tech_state"] or "")
                                            for item in files if item["tech_state"]})},
    }
    return {"ok": True, "found": True, "work": work}


# --------------------------------------------------------------------------- #
# 5. unresolved.json (Stage-3 work list, read-only)
# --------------------------------------------------------------------------- #


def _unresolved_default_path(ctx: ToolContext) -> Path:
    config = ctx.load_config()
    campus = _text(config.campus_lit_dir)
    base = Path(campus).expanduser() if campus else ctx.portable_root
    return base / "unresolved.json"


def _publisher_groups(items: list) -> list:
    counts: dict = {}
    for item in items:
        name = _text(item.get("publisher") or item.get("publisher_name")) or "unknown"
        counts[name] = counts.get(name, 0) + 1
    return [{"publisher": name, "count": counts[name]}
            for name in sorted(counts, key=lambda key: (-counts[key], key))]


def get_unresolved(ctx: ToolContext, params: dict) -> dict:
    raw_path = _text(params.get("path"))
    path = Path(raw_path).expanduser() if raw_path else _unresolved_default_path(ctx)
    limit = _int_param(params, "limit", DEFAULT_SEARCH_LIMIT, low=1,
                       high=MAX_UNRESOLVED_PAGE)
    offset = _int_param(params, "offset", 0, low=0, high=10_000_000)
    if not path.is_file():
        return {"ok": True, "found": False, "path": str(path), "total_items": 0,
                "unresolved_count": 0, "publisher_groups": [], "items": [],
                "hint": "export it from the app (Stage-3) or pass an explicit path"}
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        raise ToolError("E_UNRESOLVED_CORRUPT", "%s: %s" % (path, exc)) from None
    if not isinstance(payload, dict):
        raise ToolError("E_UNRESOLVED_CORRUPT", "top-level value is not an object")
    items = payload.get("items")
    items = items if isinstance(items, list) else []
    groups = payload.get("publisher_groups")
    if not isinstance(groups, list) or not groups:
        groups = _publisher_groups(items)
    page = [item for item in items[offset:offset + limit] if isinstance(item, dict)]
    return {"ok": True, "found": True, "path": str(path),
            "schema": payload.get("schema"),
            "job_id": payload.get("job_id"),
            "library_id": payload.get("library_id"),
            "total_items": int(payload.get("total_items") or len(items)),
            "unresolved_count": int(payload.get("unresolved_count") or len(items)),
            "publisher_groups": groups, "count": len(page),
            "limit": limit, "offset": offset, "items": page}


# --------------------------------------------------------------------------- #
# 6/7. Zotero (always read-only)
# --------------------------------------------------------------------------- #


def zotero_status(ctx: ToolContext, params: dict) -> dict:
    service = ctx.zotero()
    status = service.detect()
    payload = status.to_dict() if hasattr(status, "to_dict") else dict(status)
    with _db(ctx.portable_root, readonly=True) as database:
        roots = _library_roots(database)
    if params.get("include_alignment", True):
        try:
            payload["alignment"] = service.alignment(roots)
        except Exception as exc:  # noqa: BLE001 - an audit must not fail the probe
            payload["alignment"] = {"ok": False, "error": type(exc).__name__,
                                    "detail": str(exc)}
    payload.update({"ok": True, "library_roots": roots})
    return payload


def zotero_scan_missing(ctx: ToolContext, params: dict) -> dict:
    collection_key = _text(params.get("collection_key")) or None
    limit = _int_param(params, "limit", 50, low=1, high=500)
    payload = ctx.zotero().scan_missing_pdfs(collection_key)
    items = payload.get("items") or []
    trimmed = dict(payload)
    trimmed["items"] = items[:limit]
    trimmed["returned"] = len(trimmed["items"])
    trimmed["truncated"] = len(items) > limit
    trimmed["ok"] = True
    return trimmed


# --------------------------------------------------------------------------- #
# 8. import candidates (metadata only)
# --------------------------------------------------------------------------- #


def import_candidates(ctx: ToolContext, params: dict) -> dict:
    from ..discovery.candidates import CANDIDATES_SCHEMA, import_candidates_into_db

    library_id = _text(params.get("library_id"))
    if not library_id:
        raise ToolError("E_LIBRARY_REQUIRED", "library_id is required")
    items = params.get("items")
    file_path = _text(params.get("file_path") or params.get("path"))
    if items is None and not file_path:
        raise ToolError("E_PARAMS", "give items[] or file_path")
    if items is not None and not isinstance(items, list):
        raise ToolError("E_PARAMS", "items must be an array")

    source = file_path if not items else {"schema": CANDIDATES_SCHEMA,
                                          "items": items}
    with _db(ctx.portable_root, readonly=False) as database:
        _library_or_fail(database, library_id)
        result = import_candidates_into_db(
            database, source, library_id,
            create_job=bool(params.get("create_job", True)))
    result.pop("records", None)
    result["ok"] = True
    result["wrote_success"] = False
    return result


# --------------------------------------------------------------------------- #
# 9. controlled OA download (unattended, free/legal sources only)
# --------------------------------------------------------------------------- #


def _records_for(ctx: ToolContext, library_id: str, dois: list, work_keys: list):
    from ..discovery.bib_record import BibRecord

    records, skipped = [], []
    with _db(ctx.portable_root, readonly=True) as database:
        for doi in dois:
            row = database._conn.execute(
                "SELECT id, doi, title, first_author_family, kind, bib_json"
                " FROM works WHERE LOWER(COALESCE(doi,'')) = ?",
                (doi.casefold(),)).fetchone()
            if row is None:
                skipped.append({"doi": doi, "reason": "E_WORK_NOT_FOUND"})
                continue
            bib = _json_obj(row["bib_json"])
            records.append(BibRecord(doi=row["doi"], title=row["title"] or "",
                                     first_author_family=row["first_author_family"],
                                     authors=tuple(bib.get("authors") or ()),
                                     year=bib.get("year"), kind=row["kind"] or "ARTICLE",
                                     journal=_text(bib.get("journal")),
                                     confirmation_status="confirmed",
                                     decided_by="human", source="mcp", tier="A"))
        for key in work_keys:
            clause, args = _work_key_sql(key)
            row = database._conn.execute(
                "SELECT id, doi, title, first_author_family, kind, bib_json"
                " FROM works w WHERE " + clause, args).fetchone()
            if row is None:
                skipped.append({"work_key": key, "reason": "E_WORK_NOT_FOUND"})
                continue
            if not _text(row["doi"]):
                # OA sources are DOI-keyed: pretending otherwise would queue a
                # download that can never succeed. Stage-3 is the honest path.
                skipped.append({"work_key": key, "reason": "E_NEEDS_STAGE3"})
                continue
    return records, skipped


def _l1_only_config(config: PortableConfig) -> PortableConfig:
    """给自动化入口用的 L1-only 配置：L2 影子库开关一律压回 ``False``。

    即便用户在 ``settings.json`` 里为交互式 GUI/CLI 打开了
    ``enable_shadow_library_fallback``（那是他自己的、看着风险告知做出的决定），
    MCP 是**无人值守的自动化入口**：它没有人在回路里确认，所以绝不能碰 Sci-Hub。
    这里克隆一份配置并把开关关掉，磁盘上的用户配置不受影响。
    """
    try:
        clone = PortableConfig.from_dict(config.to_dict())
    except Exception:  # noqa: BLE001 - 克隆失败就退化成"再读一次默认值"
        clone = PortableConfig()
    # ``from_dict`` 会把历史遗留的 enabled_custom_sources 里的 scihub 迁移成开关，
    # 所以两处都要清：名单里不留名，开关强制关。
    clone.enabled_custom_sources = [name for name in clone.enabled_custom_sources
                                    if name not in LAST_RESORT_SOURCES]
    clone.enable_shadow_library_fallback = False
    # Wave 39A：外部下载器同样不进自动化入口。MCP 是无人值守的——一次调用就可能
    # 在用户屏幕上拉起 IDM 的下载框，或者把一个 URL 交给本机别的进程。这不是
    # "更快"能换来的东西，所以与影子库一起压回关闭。
    clone.external_downloader_enabled = False
    try:
        clone.validate()
    except Exception:  # noqa: BLE001 - 校验失败也不能让开关复活
        clone.enable_shadow_library_fallback = False
    return clone


def run_oa_download(ctx: ToolContext, params: dict) -> dict:
    library_id = _text(params.get("library_id"))
    if not library_id:
        raise ToolError("E_LIBRARY_REQUIRED", "library_id is required")
    dois = [str(item).strip() for item in (params.get("dois") or []) if _text(item)]
    work_keys = [str(item).strip() for item in (params.get("work_keys") or [])
                 if _text(item)]
    if not dois and not work_keys:
        raise ToolError("E_PARAMS", "give dois[] or work_keys[]")
    if len(dois) + len(work_keys) > MAX_OA_DOIS:
        raise ToolError("E_TOO_MANY_DOIS",
                        "at most %d identifiers per call" % MAX_OA_DOIS)

    # The one injected path: tests replace the whole download/archive run with a
    # deterministic fake, so nothing ever opens a socket.
    if ctx.oa_runner is not None:
        return ctx.oa_runner(ctx, {"library_id": library_id, "dois": dois,
                                   "work_keys": work_keys,
                                   "offline": bool(params.get("offline", False))})

    from ..pipeline import execute_bib_records

    with _db(ctx.portable_root, readonly=True) as database:
        _library_or_fail(database, library_id)
    records, skipped = _records_for(ctx, library_id, dois, work_keys)
    if not records:
        return {"ok": True, "requested": len(dois) + len(work_keys),
                "processed": 0, "counts": {}, "items": [], "skipped": skipped,
                "job_id": None, "unresolved": None}

    paths = init_portable_root(ctx.portable_root)
    config = _l1_only_config(ctx.load_config())
    allow_network = not bool(params.get("offline", False))
    with _db(ctx.portable_root, readonly=False) as database:
        result = execute_bib_records(database, paths, config, library_id, records,
                                     allow_network=allow_network, mode="unattended")
        job_id = result.job_id
        unresolved = None
        if job_id is not None:
            from ..reporting import export_unresolved_manifest

            campus = _text(config.campus_lit_dir)
            target = (Path(campus).expanduser() if campus
                      else ctx.portable_root) / "unresolved.json"
            try:
                unresolved = export_unresolved_manifest(database, int(job_id), target)
                unresolved = {"path": unresolved["path"],
                              "unresolved_count": unresolved["unresolved_count"],
                              "total_items": unresolved["total_items"]}
            except Exception as exc:  # noqa: BLE001 - the run itself already succeeded
                unresolved = {"path": "", "error": type(exc).__name__,
                              "detail": str(exc)}

    return {"ok": bool(result.ok), "requested": len(dois) + len(work_keys),
            "processed": len(records), "job_id": job_id,
            "counts": dict(result.counts), "items": list(result.items),
            "skipped": skipped, "unresolved": unresolved,
            "warnings": list(result.warnings)}


# --------------------------------------------------------------------------- #
# 10. archive a staging folder (always through archive_verified)
# --------------------------------------------------------------------------- #


def archive_staging(ctx: ToolContext, params: dict) -> dict:
    library_id = _text(params.get("library_id"))
    if not library_id:
        raise ToolError("E_LIBRARY_REQUIRED", "library_id is required")
    file_path = _text(params.get("file_path"))
    staging_dir = _text(params.get("staging_dir"))
    if not file_path and not staging_dir:
        config = ctx.load_config()
        campus = _text(config.campus_lit_dir)
        staging_dir = str((Path(campus).expanduser() if campus
                           else ctx.portable_root) / "staging_browser")

    with _db(ctx.portable_root, readonly=False) as database:
        _library_or_fail(database, library_id)
        if file_path:
            from ..archive import import_manual_pdf
            from ..validation import WorkTarget

            target = WorkTarget(doi=_text(params.get("doi")) or None,
                                title=_text(params.get("title")) or None,
                                first_author_family=_text(params.get("author")) or None,
                                year=params.get("year"), kind=_text(params.get("kind")) or "ARTICLE",
                                isbn=_text(params.get("isbn")) or None,
                                edition=_text(params.get("edition")) or None)
            result = import_manual_pdf(database, Path(file_path).expanduser(), target,
                                       library_id,
                                       reject_single_page=bool(
                                           params.get("reject_single_page", False)))
            return {"ok": True, "mode": "file", "library_id": library_id,
                    "counts": {"SUCCESS": 1}, "archived": 1, "rejected": 0,
                    "duplicate": 0, "item": result}

        from ..archive import import_manual_directory

        manifest = _text(params.get("manifest_path"))
        job_id = params.get("job_id")
        if job_id in ("", None):
            job_id = None
        else:
            try:
                job_id = int(job_id)
            except (TypeError, ValueError):
                raise ToolError("E_PARAM", "job_id must be an integer") from None
        result = import_manual_directory(
            database, Path(staging_dir).expanduser(), library_id,
            job_id=job_id,
            manifest_path=Path(manifest).expanduser() if manifest else None,
            move_processed=bool(params.get("move_processed", False)),
            allow_single_page=bool(params.get("allow_single_page", False)))
    counts = dict(result.get("counts") or {})
    rejected = sum(count for status, count in counts.items()
                   if status not in ("SUCCESS", "DUPLICATE"))
    result.update({"ok": True, "mode": "directory", "archived": counts.get("SUCCESS", 0),
                   "duplicate": counts.get("DUPLICATE", 0), "rejected": rejected})
    return result


# --------------------------------------------------------------------------- #
# 11/12. Zotero export & live push
# --------------------------------------------------------------------------- #


def _works_for_export(ctx: ToolContext, library_id: str, work_ids: list) -> list:
    from ..integrations.zotero import library_work_views

    with _db(ctx.portable_root, readonly=True) as database:
        library = _library_or_fail(database, library_id)
        works = library_work_views(database, library_id, library["root_path"])
    if work_ids:
        wanted = {int(item) for item in work_ids}
        works = [work for work in works if int(work["work_id"]) in wanted]
    return works


def zotero_export(ctx: ToolContext, params: dict) -> dict:
    library_id = _text(params.get("library_id"))
    if not library_id:
        raise ToolError("E_LIBRARY_REQUIRED", "library_id is required")
    fmt = _text(params.get("format")) or "bib"
    if fmt not in ("bib", "ris"):
        raise ToolError("E_PARAM", "format must be bib or ris")
    work_ids = params.get("work_ids") or []
    if not isinstance(work_ids, list):
        raise ToolError("E_PARAM", "work_ids must be an array")
    works = _works_for_export(ctx, library_id, work_ids)
    result = ctx.zotero().export(
        works, library_id=library_id, fmt=fmt,
        incremental_only=bool(params.get("incremental_only", True)),
        output_path=_text(params.get("output_path")) or None)
    result["ok"] = True
    return result


def zotero_push(ctx: ToolContext, params: dict) -> dict:
    library_id = _text(params.get("library_id"))
    if not library_id:
        raise ToolError("E_LIBRARY_REQUIRED", "library_id is required")
    work_ids = params.get("work_ids")
    if not isinstance(work_ids, list) or not work_ids:
        raise ToolError("E_PARAMS", "work_ids[] is required")
    if len(work_ids) > MAX_PUSH_WORKS:
        raise ToolError("E_TOO_MANY_WORKS",
                        "at most %d works per push" % MAX_PUSH_WORKS)
    works = _works_for_export(ctx, library_id, work_ids)
    if not works:
        raise ToolError("E_WORK_NOT_FOUND", "no requested work belongs to this library")
    result = ctx.zotero().push(works)
    result["ok"] = True
    result["requested"] = len(work_ids)
    result["matched"] = len(works)
    return result


# --------------------------------------------------------------------------- #
# 13/14. Agent adjudication — the file protocol behind the sidebar skill
# --------------------------------------------------------------------------- #


def _deny_registry_lookup(_doi):
    """``offline=true`` 的注入点：注册机构一律查不到，Class B 必然被拦下。"""
    return None


def get_adjudication_batch(ctx: ToolContext, params: dict) -> dict:
    from ..discovery.adjudication import AdjudicationError, read_adjudication_request

    batch_id = _text(params.get("batch_id")) or None
    offset = _int_param(params, "offset", 0, low=0, high=10_000_000)
    limit = _int_param(params, "limit", 25, low=1, high=50)
    try:
        return read_adjudication_request(ctx.portable_root, batch_id=batch_id,
                                         offset=offset, limit=limit)
    except AdjudicationError as exc:
        raise ToolError(exc.code, exc.detail) from None


def submit_adjudication(ctx: ToolContext, params: dict) -> dict:
    from ..discovery.adjudication import (AdjudicationError,
                                          validate_and_save_adjudication)

    batch_id = _text(params.get("batch_id"))
    if not batch_id:
        raise ToolError("E_BATCH_REQUIRED", "batch_id is required")
    decisions = params.get("decisions")
    if decisions in (None, "", [], {}):
        raise ToolError("E_DECISIONS_REQUIRED", "decisions[] is required")
    offline = bool(params.get("offline", False))
    proxy_url = None if offline else getattr(ctx.load_config(), "proxy_url", None)
    try:
        result = validate_and_save_adjudication(
            ctx.portable_root, batch_id, decisions,
            proxy_url=proxy_url,
            lookup_fn=_deny_registry_lookup if offline else None)
    except AdjudicationError as exc:
        raise ToolError(exc.code, exc.detail) from None
    # 只回摘要与逐条裁决：整份 result 已经落盘，agent 的重试没必要再搬一遍。
    return {"ok": True, "batch_id": result["batch_id"],
            "result_path": result["result_path"], "summary": result["summary"],
            "decisions": result["decisions"], "wrote_library": False}


# --------------------------------------------------------------------------- #
# 15/16/17. AI search loop — brief, L1 quick search, verified submission
# --------------------------------------------------------------------------- #

_SEARCH_ACADEMIC_KEYS = ("mode", "year_from", "year_to", "work_types", "language",
                         "quality_tier", "author", "journal", "sources")


def _offline_http_get(_url, _headers=None, _timeout=10.0):
    return None, "", "offline"


def _offline_http_get_json(_url, _headers=None, _timeout=10.0):
    return None, None, "offline"


def _compact_search_hit(hit: dict) -> dict:
    return {
        "title": _text(hit.get("title")),
        "doi": _text(hit.get("doi")),
        "authors": [str(a) for a in (hit.get("authors") or [])][:20],
        "year": hit.get("year"),
        "journal": _text(hit.get("journal")),
        "kind": _text(hit.get("kind") or hit.get("doc_type")),
        "cited_by_count": hit.get("cited_by_count") or 0,
        "quality_filtered": bool(hit.get("quality_filtered")),
        "quality_filter_reason": _text(hit.get("quality_filter_reason")),
        "quality_score": int(hit.get("quality_score") or 0),
        "sources": [str(s) for s in (hit.get("search_sources") or []) if s],
    }


def get_search_brief(ctx: ToolContext, params: dict) -> dict:
    from ..discovery.search_ai import read_search_brief

    brief_id = _text(params.get("brief_id"))
    brief = read_search_brief(ctx.portable_root, brief_id)
    if brief is None:
        raise ToolError("E_BRIEF_MISSING",
                        brief_id or "no search_brief.json on disk")
    session_id = _text(brief.get("submitted_session_id"))
    return {"ok": True, "found": True, "brief_id": _text(brief.get("brief_id")),
            "submitted": bool(session_id), "submitted_session_id": session_id,
            "brief": brief}


def search_academic(ctx: ToolContext, params: dict) -> dict:
    """L1-only multi-source quick search; read-only, never writes a session."""
    from ..discovery.search_engine import (SearchParams, build_cnki_query,
                                           ensure_params)
    from ..discovery.search_quality import merge_hits, rank_hits
    from ..discovery.search_sources import search_all_sources

    query = _text(params.get("query"))
    if not query:
        raise ToolError("E_QUERY_REQUIRED", "query is required")
    data: dict = {"query": query,
                  "target_count": _int_param(params, "target_count", DEFAULT_SEARCH_LIMIT,
                                             low=1, high=MAX_SEARCH_LIMIT)}
    for key in _SEARCH_ACADEMIC_KEYS:
        if key in params and params[key] is not None and params[key] != "":
            data[key] = params[key]
    try:
        search_params = ensure_params(SearchParams(**data))
    except (TypeError, ValueError) as exc:
        raise ToolError("E_PARAM", str(exc)[:300]) from None
    offline = bool(params.get("offline", False))
    http_get = _offline_http_get if offline else ctx.http_get
    http_get_json = _offline_http_get_json if offline else ctx.http_get_json
    raw_hits, statuses = search_all_sources(
        search_params, http_get=http_get, http_get_json=http_get_json)
    merged = merge_hits(raw_hits)
    ranked = rank_hits(merged, search_params.query, tier=search_params.quality_tier)
    passed = [hit for hit in ranked if not hit.get("quality_filtered")]
    filtered = [hit for hit in ranked if hit.get("quality_filtered")]
    limit = min(int(search_params.target_count), MAX_SEARCH_LIMIT)
    selected = passed[:limit]
    if len(selected) < limit:
        selected = selected + filtered[:limit - len(selected)]
    items = [_compact_search_hit(hit) for hit in selected[:MAX_SEARCH_LIMIT]]
    return {"ok": True, "query": search_params.query, "count": len(items),
            "items": items, "offline": offline,
            "sources": {name: status.as_dict() for name, status in statuses.items()},
            "stats": {"raw": len(raw_hits), "merged": len(merged),
                      "returned": len(items), "passed": len(passed),
                      "filtered": len(filtered)},
            "cnki_query": build_cnki_query(search_params.query, search_params.author,
                                           search_params.journal, search_params.year_from,
                                           search_params.year_to)}


def submit_search_result(ctx: ToolContext, params: dict) -> dict:
    from ..discovery.search_ai import read_search_brief, update_search_brief_submission
    from ..discovery.search_engine import SearchParams, verify_ai_search_result
    from ..discovery.search_quality import QUALITY_TIERS
    from ..pipeline.discovery_store import DiscoverySessionStore

    brief_id = _text(params.get("brief_id"))
    brief = read_search_brief(ctx.portable_root, brief_id)
    if brief_id and brief is None:
        raise ToolError("E_BRIEF_MISSING", brief_id)
    items = params.get("items")
    if not isinstance(items, list) or not items:
        raise ToolError("E_ITEMS_REQUIRED", "items[] is required and must be a non-empty list")
    tier = _text(params.get("quality_tier")).casefold()
    if tier and tier not in QUALITY_TIERS:
        raise ToolError("E_PARAM", "quality_tier must be one of: %s" % ", ".join(QUALITY_TIERS))
    if brief and isinstance(brief.get("params"), dict):
        data = dict(brief["params"])
    else:
        query = _text(params.get("query"))
        if not query:
            raise ToolError("E_BRIEF_MISSING",
                            "no search brief on disk; request one from the discovery page")
        data = {"query": query}
    if tier:
        data["quality_tier"] = tier
    try:
        search_params = SearchParams(**data)
    except (TypeError, ValueError) as exc:
        raise ToolError("E_PARAM", str(exc)[:300]) from None
    summary = _text(params.get("summary"))[:1200]
    cnki_query = _text(params.get("cnki_query"))[:500]
    parsed = {"summary": summary, "cnki_query": cnki_query, "items": list(items),
              "parse_mode": "mcp", "warnings": []}
    offline = bool(params.get("offline", False))
    http_get = _offline_http_get if offline else ctx.http_get
    http_get_json = _offline_http_get_json if offline else ctx.http_get_json
    try:
        store = DiscoverySessionStore(ctx.portable_root)
        result = verify_ai_search_result(parsed, search_params, store=store,
                                         http_get=http_get, http_get_json=http_get_json)
    except Exception as exc:  # noqa: BLE001 - surface as a stable tool error
        raise ToolError("E_SEARCH_FAILED", str(exc)[:300]) from None
    session_id = _text(result.get("session_id"))
    saved_brief_id = _text((brief or {}).get("brief_id"))
    if saved_brief_id and session_id:
        try:
            update_search_brief_submission(ctx.portable_root, saved_brief_id, session_id)
        except OSError:
            pass
    return {"ok": True, "session_id": session_id, "brief_id": saved_brief_id,
            "submitted": bool(session_id),
            "summary": result.get("summary") or summary,
            "cnki_query": result.get("cnki_query") or cnki_query,
            "stats": result.get("stats") or {},
            "session": result.get("session") or {},
            "offline": offline, "wrote_library": False}


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #

_LIBRARY_ID = {"type": "string",
               "description": "Library id as returned by litman_list_libraries."}

_TOOLS: tuple[Tool, ...] = (
    Tool(
        name="litman_list_libraries",
        title="List literature libraries",
        description=("列出所有已登记的文献库 / List every registered library with its "
                     "root path and work/file counts. Read-only."),
        input_schema=_schema(),
        handler=list_libraries,
        readonly=True,
    ),
    Tool(
        name="litman_search_works",
        title="Search works",
        description=("中英文混合检索本地书目（DOI、标题、作者、刊名、摘要、CSTR/CNKI 等）/"
                     "Search the local bibliography with the same FTS5 trigram + LIKE "
                     "path the GUI uses. Returns a compact list (max 50). Read-only."),
        input_schema=_schema({
            "query": {"type": "string", "description": "检索词 / free-text query"},
            "library_id": _LIBRARY_ID,
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_LIMIT,
                      "default": DEFAULT_SEARCH_LIMIT,
                      "description": "每页条数，硬上限 50 / page size, hard cap 50"},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        }, ["query"]),
        handler=search_works,
        readonly=True,
    ),
    Tool(
        name="litman_locate_pdf",
        title="Locate an archived PDF",
        description=("按 DOI / work_key（cstr:、cnki:、fp: …）/ work_id / 标题定位本地已归档 "
                     "PDF 的绝对路径，供直接读取全文精读。Find the absolute path of an "
                     "archived PDF by DOI, namespaced work key, work id or fuzzy title. "
                     "Returns {found, count, matches[]} including abstract and file size. "
                     "Read-only."),
        input_schema=_schema({
            "doi": {"type": "string"},
            "work_key": {"type": "string",
                         "description": "Namespaced key: fp:… / cstr:… / cnki:… / wanfang:… / vip:…"},
            "work_id": {"type": "integer"},
            "title": {"type": "string", "description": "模糊匹配标题 / fuzzy title match"},
            "library_id": _LIBRARY_ID,
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LOCATE_LIMIT,
                      "default": DEFAULT_LOCATE_LIMIT},
        }),
        handler=locate_pdf,
        readonly=True,
    ),
    Tool(
        name="litman_get_work",
        title="Get one work",
        description=("按 work_id 或 DOI 返回单篇完整书目（含 abstract、external_ids、files、"
                     "evidence）/ Full bibliographic record for one work. Read-only."),
        input_schema=_schema({
            "work_id": {"type": "integer"},
            "doi": {"type": "string"},
            "library_id": _LIBRARY_ID,
        }),
        handler=get_work,
        readonly=True,
    ),
    Tool(
        name="litman_get_unresolved",
        title="Read the unresolved manifest",
        description=("只读读取 unresolved.json（Stage-3 待校园网下载清单），返回出版商分组统计"
                     "与分页条目 / Read the Stage-3 manifest with publisher groups and a "
                     "page of items. Read-only."),
        input_schema=_schema({
            "path": {"type": "string", "description": "默认 <campus_lit_dir>/unresolved.json"},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_UNRESOLVED_PAGE,
                      "default": DEFAULT_SEARCH_LIMIT},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
        }),
        handler=get_unresolved,
        readonly=True,
    ),
    Tool(
        name="litman_zotero_status",
        title="Zotero status",
        description=("只读探测本地 Zotero（4 层探测）并体检 baseAttachmentPath 对齐 / "
                     "Read-only Zotero probe plus a baseAttachmentPath audit. Never writes "
                     "zotero.sqlite or prefs.js."),
        input_schema=_schema({
            "include_alignment": {"type": "boolean", "default": True},
        }),
        handler=zotero_status,
        readonly=True,
    ),
    Tool(
        name="litman_zotero_scan_missing",
        title="Zotero items missing a PDF",
        description=("只读扫描 Zotero 里缺 PDF / 断链的条目 / List Zotero items that have no "
                     "usable local PDF (missing attachment or broken link). Read-only."),
        input_schema=_schema({
            "collection_key": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
        }),
        handler=zotero_scan_missing,
        readonly=True,
    ),
    Tool(
        name="litman_import_candidates",
        title="Import discovery candidates",
        description=("导入 lm.candidates.v1 结构化条目或清单文件（只写元数据与作业，"
                     "绝不写 SUCCESS、绝不移动文件）/ Import structured candidates into a "
                     "library. Metadata + a CANDIDATE_IMPORT job only; never writes SUCCESS."),
        input_schema=_schema({
            "library_id": _LIBRARY_ID,
            "items": {"type": "array", "items": {"type": "object"},
                      "description": "lm.candidates.v1 items[]"},
            "file_path": {"type": "string", "description": "candidates.json 路径"},
            "create_job": {"type": "boolean", "default": True},
        }, ["library_id"]),
        handler=import_candidates,
        readonly=False,
    ),
    Tool(
        name="litman_run_oa_download",
        title="Run controlled OA download",
        description=("对指定 DOI / work_key 运行受控无人值守下载，只走 L1 合法渠道（期刊 OA 页面 / "
                     "预印本 / 聚合 API / 图书馆订阅 / 馆际互借与 NSTL）并走 archive_verified 归档；"
                     "下不动的写入 unresolved.json。影子库（L2）不在 MCP 暴露，必须人工确认后自行处理 / "
                     "Run unattended L1 lawful-channel downloads and archive through "
                     "archive_verified; the L2 shadow-library fallback is never exposed over MCP. "
                     "Max 50 identifiers."),
        input_schema=_schema({
            "library_id": _LIBRARY_ID,
            "dois": {"type": "array", "items": {"type": "string"}},
            "work_keys": {"type": "array", "items": {"type": "string"}},
            "offline": {"type": "boolean", "default": False,
                        "description": "true = 不发任何网络请求"},
        }, ["library_id"]),
        handler=run_oa_download,
        readonly=False,
    ),
    Tool(
        name="litman_archive_staging",
        title="Archive staged PDFs",
        description=("把 staging_browser（或指定目录/单文件）里的 PDF 走 manual_import / "
                     "archive_verified 校验归档，返回归档/拒绝/重复统计 / Claim staged PDFs "
                     "through manual_import and archive_verified. Reports archived, "
                     "duplicate and rejected counts."),
        input_schema=_schema({
            "library_id": _LIBRARY_ID,
            "staging_dir": {"type": "string"},
            "file_path": {"type": "string"},
            "manifest_path": {"type": "string"},
            "job_id": {"type": "integer"},
            "doi": {"type": "string"},
            "title": {"type": "string"},
            "author": {"type": "string"},
            "year": {"type": "integer"},
            "kind": {"type": "string", "enum": ["ARTICLE", "BOOK", "CHAPTER"]},
            "isbn": {"type": "string"},
            "edition": {"type": "string"},
            "allow_single_page": {"type": "boolean", "default": False},
            "reject_single_page": {"type": "boolean", "default": False},
            "move_processed": {"type": "boolean", "default": False},
        }, ["library_id"]),
        handler=archive_staging,
        readonly=False,
    ),
    Tool(
        name="litman_zotero_export",
        title="Export BibLaTeX/RIS",
        description=("把库（或选定 work_ids）导出为增量 BibLaTeX / RIS 文件 / Export a library "
                     "or selected works as BibLaTeX or RIS for Zotero."),
        input_schema=_schema({
            "library_id": _LIBRARY_ID,
            "work_ids": {"type": "array", "items": {"type": "integer"}},
            "format": {"type": "string", "enum": ["bib", "ris"], "default": "bib"},
            "incremental_only": {"type": "boolean", "default": True},
            "output_path": {"type": "string"},
        }, ["library_id"]),
        handler=zotero_export,
        readonly=False,
    ),
    Tool(
        name="litman_zotero_push",
        title="Push works to Zotero",
        description=("把选定 work_ids 实时推送到运行中的 Zotero（/connector/saveItems，"
                     "硬上限 50 篇）/ Push selected works to a running Zotero via its "
                     "connector endpoint (hard cap 50)."),
        input_schema=_schema({
            "library_id": _LIBRARY_ID,
            "work_ids": {"type": "array", "items": {"type": "integer"},
                         "minItems": 1, "maxItems": MAX_PUSH_WORKS},
        }, ["library_id", "work_ids"]),
        handler=zotero_push,
        readonly=False,
    ),
    Tool(
        name="litman_get_adjudication_batch",
        title="Read the pending adjudication batch",
        description=("只读读取待核实引文批次（lm.adjudicate_request.v1）：每条给出 row_id、"
                     "mode（decide=从候选择一 / recover=补 DOI）、原引用、脚本解析结果与真实"
                     "候选白名单 / Read the pending adjudication batch the discovery script "
                     "wrote. Class A items (mode=decide) list a whitelist of real candidate "
                     "DOIs you may choose from; Class B items (mode=recover) have none. "
                     "Read-only."),
        input_schema=_schema({
            "batch_id": {"type": "string",
                         "description": "批次 id；给了就必须匹配，缺省则读最新批次"},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 25},
        }),
        handler=get_adjudication_batch,
        readonly=True,
    ),
    Tool(
        name="litman_submit_adjudication",
        title="Submit adjudication decisions",
        description=("提交逐条裁决：{\"row_id\", \"doi\", \"reason\", \"confidence\"}。服务端按 "
                     "ADR-0002 硬门逐条复核——Class A 的 DOI 必须在候选白名单内，作者不一致时"
                     "须题名/卷页/年份三项同时成立；Class B 的 DOI 必须由注册机构活着返回记录。"
                     "结论落盘为 lm.adjudicate_result.json，绝不写库 / Submit one decision per "
                     "row. Every verdict is re-checked server-side against ADR-0002; blocked "
                     "rows are reported, never downgraded into an acceptance. Writes only the "
                     "result file, never the library."),
        input_schema=_schema({
            "batch_id": {"type": "string"},
            "decisions": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "row_id": {"type": "string"},
                    "doi": {"type": ["string", "null"],
                            "description": "选不出来就 null，不要猜"},
                    "reason": {"type": "string"},
                    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                },
                "required": ["row_id"],
            }},
            "offline": {"type": "boolean", "default": False,
                        "description": "true = 不联网核验（Class B 会被全部拦下）"},
        }, ["batch_id", "decisions"]),
        handler=submit_adjudication,
        readonly=False,
    ),
    Tool(
        name="litman_get_search_brief",
        title="Read the current search brief",
        description=("只读读取 AI 检索简报（staging_discovery/search_brief.json）：brief_id、"
                     "query、params、cnki_query、起止标记与完整提示词 / Read the search brief "
                     "written by the panoramic prompt endpoint (query, params, markers, prompt). "
                     "Read-only; fails with E_BRIEF_MISSING when no brief matches."),
        input_schema=_schema({
            "brief_id": {"type": "string",
                         "description": "简报 id；给了就必须匹配，缺省读最新简报"},
        }),
        handler=get_search_brief,
        readonly=True,
    ),
    Tool(
        name="litman_search_academic",
        title="Run L1 multi-source quick search",
        description=("对研究主题做 L1 合法公开源并发快检（OpenAlex / Semantic Scholar / Crossref / "
                     "Europe PMC / PubScholar），合并去重并按三档质量过滤排序；只读、不写会话、"
                     "永不包含影子库，最多返回 50 篇 / L1-only multi-source quick search over five "
                     "lawful public APIs, merged/deduped/quality-ranked. Read-only, never touches "
                     "shadow libraries, capped at 50 items."),
        input_schema=_schema({
            "query": {"type": "string"},
            "mode": {"type": "string", "enum": ["quick", "ai"], "default": "quick"},
            "year_from": {"type": "integer"},
            "year_to": {"type": "integer"},
            "work_types": {"type": "string"},
            "language": {"type": "string", "enum": ["bilingual", "zh", "en"],
                         "default": "bilingual"},
            "quality_tier": {"type": "string", "enum": ["loose", "standard", "strict"],
                             "default": "standard"},
            "target_count": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_LIMIT,
                             "default": DEFAULT_SEARCH_LIMIT},
            "author": {"type": "string"},
            "journal": {"type": "string"},
            "sources": {"type": "array", "items": {"type": "string"}},
            "offline": {"type": "boolean", "default": False,
                        "description": "true = 不发任何网络请求"},
        }, ["query"]),
        handler=search_academic,
        readonly=True,
    ),
    Tool(
        name="litman_submit_search_result",
        title="Submit AI search candidates for verification",
        description=("提交 AI 检索结果（brief_id / summary / cnki_query / items / quality_tier / "
                     "offline）：服务端对每条候选强制验真（DOI / 题名匹配注册机构）后写入发现会话，"
                     "并把 session_id 写回 search_brief.json；不写文献库、不写 Zotero / Submit "
                     "AI-suggested candidates for mandatory server-side verification into a "
                     "discovery session; the session id is written back to the brief. Never "
                     "writes the library or Zotero."),
        input_schema=_schema({
            "brief_id": {"type": "string"},
            "query": {"type": "string",
                      "description": "没有简报时的最小检索词（可选，优先级低于简报）"},
            "summary": {"type": "string"},
            "cnki_query": {"type": "string"},
            "items": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "doi": {"type": "string",
                            "description": "不确定就留空字符串，严禁编造"},
                    "authors": {"type": ["array", "string"],
                                "items": {"type": "string"}},
                    "year": {"type": ["integer", "string", "null"]},
                    "journal": {"type": "string"},
                    "stance": {"type": "string",
                               "enum": ["seminal", "review", "support", "oppose", "recent"]},
                    "ai_reason": {"type": "string"},
                    "ai_quality_flag": {"type": "string", "enum": ["ok", "low"]},
                    "ai_filter_reason": {"type": "string"},
                },
            }},
            "quality_tier": {"type": "string", "enum": ["loose", "standard", "strict"]},
            "offline": {"type": "boolean", "default": False,
                        "description": "true = 不联网验真（候选全部留在未验真状态）"},
        }, ["items"]),
        handler=submit_search_result,
        readonly=False,
    ),
)

TOOLS: tuple[Tool, ...] = _TOOLS
TOOL_MAP: dict[str, Tool] = {tool.name: tool for tool in _TOOLS}

#: Names no client may ever find here. Kept explicit so the safety audit reads as
#: a contract, not as an absence somebody has to prove. ``scihub`` stays listed on
#: purpose: ADR-0005 allows it only as a human-confirmed L2 fallback, and MCP is an
#: automated surface, so it must never grow a tool for it.
FORBIDDEN_TOOL_HINTS = ("apply", "delete", "remove", "move", "overwrite", "scihub",
                        "shell", "exec")


def tool_descriptors() -> list:
    """``tools/list`` payload — pure data, no side effects."""
    return [tool.describe() for tool in _TOOLS]


def tool_summaries() -> list:
    """Compact ``{name, title, description, readonly}`` for the settings page."""
    return [{"name": tool.name, "title": tool.title,
             "description": tool.description, "readonly": tool.readonly}
            for tool in _TOOLS]
