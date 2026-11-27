"""One-way report export from the authoritative DB (R2-11C / §6.7 / §11.1).

The success list is deliberately narrow: an item only appears there when its
state is SUCCESS **and** the library actually holds a matching archived file.
DOWNLOADED / VERIFIED / LEGACY_UNVERIFIED never qualify.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path

from ..acquisition.sources import sanitize_url

FIELDS = ("doi", "library_id", "stage", "state", "source", "error_code", "archived_rel_path")


def _safe(value) -> str:
    if value is None:
        return ""
    text = str(value)
    if text.startswith(("http://", "https://")):
        return sanitize_url(text)
    return text


def _job(db, job_id: int) -> dict:
    row = db._conn.execute("SELECT id, library_id, state FROM jobs WHERE id = ?",
                           (job_id,)).fetchone()
    if row is None:
        raise KeyError("job %s not found" % job_id)
    return dict(row)


def _archived_path(db, library_id: str, doi: str | None) -> str | None:
    if not doi:
        return None
    work = db.get_work_by_doi(doi)
    if work is None:
        return None
    library = db.get_library(library_id)
    if library is None:
        return None
    root = Path(library["root_path"])
    for link in db.list_work_files(work_id=work["id"], library_id=library_id):
        if (root / link["rel_path"]).is_file():
            return link["rel_path"]
    return None


def collect_rows(db, job_id: int) -> list:
    job = _job(db, job_id)
    rows = db._conn.execute(
        "SELECT doi_key, stage, state, source, error_code FROM job_items"
        " WHERE job_id = ? ORDER BY doi_key", (job_id,)).fetchall()
    out = []
    for row in rows:
        archived = _archived_path(db, job["library_id"], row["doi_key"])
        success = row["state"] == "SUCCESS" and archived is not None
        out.append({
            "doi": _safe(row["doi_key"]),
            "library_id": _safe(job["library_id"]),
            "stage": _safe(row["stage"]),
            "state": _safe(row["state"]),
            "source": _safe(row["source"]),
            "error_code": _safe(row["error_code"]),
            "archived_rel_path": _safe(archived),
            "_success": success,
        })
    return out


def export_doi_lists(db, job_id: int, out_dir) -> dict:
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    rows = collect_rows(db, job_id)

    success = [row for row in rows if row["_success"]]
    review = [row for row in rows if not row["_success"] and row["state"] in ("DOWNLOADED", "VERIFIED")]
    failed = [row for row in rows if not row["_success"] and row["state"] not in ("DOWNLOADED", "VERIFIED")]

    paths = {}
    for name, subset in (("success_dois.txt", success), ("failed_dois.txt", failed),
                         ("review_dois.txt", review)):
        path = target / name
        path.write_text("".join(row["doi"] + "\n" for row in subset), encoding="utf-8")
        paths[name] = {"path": str(path), "count": len(subset)}
    return {"job_id": job_id, "lists": paths,
            "success_requires_archived": True}


def export_job_report(db, job_id: int, *, fmt: str, output_path) -> dict:
    rows = collect_rows(db, job_id)
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    if fmt == "json":
        payload = {"job_id": job_id, "generated_from": "db",
                   "items": [{k: row[k] for k in FIELDS} for row in rows]}
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    elif fmt == "csv":
        with path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            for row in rows:
                writer.writerow({k: row[k] for k in FIELDS})
    elif fmt == "txt":
        lines = ["job %d" % job_id, ""]
        for row in rows:
            lines.append("%s\t%s\t%s" % (row["doi"], row["state"], row["archived_rel_path"]))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    else:
        raise ValueError("unsupported format: %s" % fmt)

    return {"job_id": job_id, "format": fmt, "path": str(path), "rows": len(rows),
            "success_rows": sum(1 for row in rows if row["_success"])}
