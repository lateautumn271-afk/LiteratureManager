"""Legacy import: snapshot first, sanitise always, never touch the source files.

Rules enforced here (R2-07B / R6-36B / §4.1 / A-02 / A-03 / A-22):
    * every legacy input is hashed and registered as LEGACY_UNVERIFIED;
    * a database backup is taken before any bookkeeping;
    * credential values never reach config, DB, or report — only field names and
      suggested environment variables;
    * a legacy DOI is never promoted to SUCCESS just because it exists.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

from ..acquisition.sources import SENSITIVE_PARAMS, sanitize_mapping
from ..intake import doi as doi_mod
from ..validation.pdf_tech import sha256_of

SAFE_CONFIG_KEYS = {
    "naming_mode", "custom_template", "concurrency", "retries", "retry_backoff",
    "api_rps", "use_europepmc", "use_bhl", "use_archive", "timeout", "timeout_seconds",
    "max_workers", "use_scihub", "download_dir", "output_dir", "proxy", "verify_tls",
}
EXPLICIT_SENSITIVE = {
    "core_api_key", "openalex_api_key", "bhl_api_key", "unpaywall_email",
    "crossref_mailto", "openalex_mailto",
}


class MigrationError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


def env_name(field: str) -> str:
    return "LM_" + re.sub(r"[^A-Z0-9]+", "_", field.upper()).strip("_")


def _is_sensitive(key: str) -> bool:
    lowered = str(key).lower()
    return lowered in EXPLICIT_SENSITIVE or lowered in SENSITIVE_PARAMS or \
        any(hint in lowered for hint in ("api_key", "apikey", "token", "secret", "password",
                                         "mailto", "email", "credential"))


def split_config(raw: dict) -> tuple:
    """Return (safe mapping, sensitive field names). Values of secrets are dropped."""
    safe, secrets = {}, []
    for key, value in (raw or {}).items():
        if _is_sensitive(key):
            secrets.append(str(key))
            continue
        if key in SAFE_CONFIG_KEYS and not isinstance(value, (dict, list)):
            safe[key] = value
    return sanitize_mapping(safe), sorted(secrets)


def _register(db, library_id, path: Path, sha: str) -> None:
    with db.tx():
        db._conn.execute(
            "INSERT INTO legacy_imports (library_id, source_path, snapshot_sha256, status,"
            " imported_at) VALUES (?, ?, ?, 'LEGACY_UNVERIFIED', datetime('now'))",
            (library_id, str(path), sha))


def migrate_legacy(db, config, *, library_id: str | None = None, doi_txt=None,
                   scihub_config=None, openalex_config=None, badpdf_xlsx=None) -> dict:
    inputs = [p for p in (doi_txt, scihub_config, openalex_config, badpdf_xlsx) if p]
    for path in inputs:
        if not Path(path).is_file():
            raise MigrationError("E_LEGACY_INPUT", str(path))

    report = {
        "snapshots": [],
        "backup": None,
        "config": {},
        "credentials_to_configure_via_env": [],
        "doi": {"imported": 0, "verified_present": [], "relocated_by_hash": [],
                "missing_pdf_need_fetch": [], "unverified_or_review": []},
        "badpdf_cache": None,
        "source_files_modified": False,
    }

    if inputs:
        report["backup"] = db.backup_database()

    for path in inputs:
        sha = sha256_of(Path(path))
        _register(db, library_id, Path(path), sha)
        report["snapshots"].append({"path": str(path), "sha256": sha,
                                    "status": "LEGACY_UNVERIFIED"})

    for label, path in (("scihub", scihub_config), ("openalex", openalex_config)):
        if not path:
            continue
        try:
            raw = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MigrationError("E_LEGACY_CONFIG", "%s: %s" % (label, exc)) from exc
        safe, secrets = split_config(raw if isinstance(raw, dict) else {})
        report["config"][label] = safe
        for name in secrets:
            entry = {"field": name, "env": env_name(name)}
            if entry not in report["credentials_to_configure_via_env"]:
                report["credentials_to_configure_via_env"].append(entry)

    if doi_txt:
        text = Path(doi_txt).read_text(encoding="utf-8", errors="replace")
        dois = []
        for line in text.splitlines():
            for item in doi_mod.normalize_line(line):
                if item.key and item.key not in dois:
                    dois.append(item.key)
        report["doi"]["imported"] = len(dois)
        if library_id:
            report["doi"].update(_reconcile(db, library_id, dois))

    if badpdf_xlsx:
        report["badpdf_cache"] = _read_badpdf(Path(badpdf_xlsx))

    return report


def _reconcile(db, library_id: str, dois: list) -> dict:
    library = db.get_library(library_id)
    if library is None:
        raise MigrationError("E_LIBRARY_MISSING", library_id)
    root = Path(library["root_path"])
    out = {"verified_present": [], "relocated_by_hash": [], "missing_pdf_need_fetch": [],
           "unverified_or_review": []}

    for doi in dois:
        work = db.get_work_by_doi(doi)
        if work is None:
            out["missing_pdf_need_fetch"].append(doi)
            continue
        links = db.list_work_files(work_id=work["id"], library_id=library_id)
        if not links:
            out["missing_pdf_need_fetch"].append(doi)
            continue
        resolved = False
        for link in links:
            path = root / link["rel_path"]
            if path.is_file() and sha256_of(path) == link["sha256"]:
                out["verified_present"].append(doi)
                resolved = True
                break
            if not path.is_file():
                moved = _find_by_hash(root, link["sha256"])
                if moved is not None:
                    db.move_file_record(library_id, link["rel_path"],
                                        str(moved.relative_to(root)).replace(os.sep, "/"))
                    out["relocated_by_hash"].append(doi)
                    resolved = True
                    break
        if not resolved:
            out["missing_pdf_need_fetch"].append(doi)
    return out


def _find_by_hash(root: Path, sha: str) -> Path | None:
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != ".staging"]
        for name in filenames:
            if not name.lower().endswith(".pdf"):
                continue
            candidate = Path(current) / name
            try:
                if candidate.stat().st_size and sha256_of(candidate) == sha:
                    return candidate
            except OSError:
                continue
    return None


def _read_badpdf(path: Path) -> dict:
    """Optional, read-only: the old cache is a hint, never identity proof."""
    try:
        import openpyxl  # type: ignore
    except ImportError:
        return {"available": False, "reason": "openpyxl not installed"}
    try:
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": type(exc).__name__}
    try:
        sheet = book[book.sheetnames[0]]
        rows = sum(1 for _ in sheet.iter_rows(values_only=True))
    finally:
        book.close()
    return {"available": True, "rows": rows, "note": "reference statistics only"}
