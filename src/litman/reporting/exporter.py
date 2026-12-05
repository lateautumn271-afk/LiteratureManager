"""One-way report export from the authoritative DB (R2-11C / §6.7 / §11.1).

The success list is deliberately narrow: an item only appears there when its
state is SUCCESS **and** the library actually holds a matching archived file.
DOWNLOADED / VERIFIED / LEGACY_UNVERIFIED never qualify.
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path

from ..acquisition.sources import sanitize_url

FIELDS = ("doi", "library_id", "stage", "state", "source", "error_code", "archived_rel_path")

#: 出口桥的清单格式标识。入口桥（``manual-import --dir --manifest``）只认这一个
#: 字符串，改它等于改两家之间的契约。
MANIFEST_SCHEMA = "lm.unresolved_manifest.v1"

#: DOI 注册前缀 → 出版商短名。只做**提示**，绝不用于任何判定：同一出版商也可能
#: 把闭源文献托管在别处，Stage-3 的浏览器仍然以 DOI 解析结果的落地页为准。
PUBLISHER_PREFIXES = (
    (("10.1016/", "10.1006/", "10.1053/", "10.1054/", "10.1067/", "10.1078/"), "elsevier"),
    (("10.1002/", "10.1111/", "10.1029/", "10.1034/", "10.1046/", "10.1096/",
      "10.1113/", "10.1155/", "10.15252/"), "wiley"),
    (("10.1007/", "10.1023/", "10.1186/", "10.1057/", "10.1134/"), "springer"),
    (("10.1038/",), "nature"),
    (("10.1126/",), "science"),
    (("10.1021/",), "acs"),
    (("10.1039/",), "rsc"),
    (("10.1088/",), "iop"),
    (("10.1080/", "10.4324/", "10.3109/"), "taylor_francis"),
    (("10.2307/",), "jstor"),
    (("10.1093/",), "oup"),
    (("10.1017/",), "cup"),
    (("10.1109/",), "ieee"),
    (("10.1103/",), "aps"),
    (("10.1145/",), "acm"),
    (("10.1177/",), "sage"),
    (("10.1073/",), "pnas"),
    (("10.1063/",), "aip"),
    (("10.1152/",), "aps_physiology"),
    (("10.1146/",), "annual_reviews"),
    (("10.1056/",), "nejm"),
)

#: Stage-3 的执行顺序：低摩擦出版商先跑，需要人工验证的置后。
# 依据是"这一家会不会在下载中途弹登录/条款/人机验证"，不是学术声望——先让能自动
# 完成的量跑满，再把人要介入的集中到最后，否则一次验证就能把整批卡死。
PUBLISHER_FRICTION_TIER = {
    "springer": "low_friction",
    "nature": "low_friction",
    "cup": "low_friction",
    "rsc": "low_friction",
    "ieee": "low_friction",
    "aps": "low_friction",
    "acm": "low_friction",
    "oup": "low_friction",
    "sage": "low_friction",
    "iop": "low_friction",
    "jstor": "low_friction",
    "wiley": "human_likely",
    "elsevier": "human_likely",
    "pnas": "human_likely",
    "taylor_francis": "human_likely",
    "acs": "human_likely",
    "science": "human_likely",
    "aip": "human_likely",
    "aps_physiology": "human_likely",
    "annual_reviews": "human_likely",
    "nejm": "human_likely",
    "unknown": "human_likely",
}

#: 稳定排序键：索引即优先级。不在表里的出版商排在已知项之后、``unknown`` 之前。
PUBLISHER_EXECUTION_ORDER = tuple(PUBLISHER_FRICTION_TIER)


def publisher_tier(hint: str | None) -> str:
    return PUBLISHER_FRICTION_TIER.get(str(hint or "unknown"), "human_likely")


def _execution_rank(hint: str) -> int:
    try:
        return PUBLISHER_EXECUTION_ORDER.index(hint)
    except ValueError:
        return PUBLISHER_EXECUTION_ORDER.index("unknown")


# Windows 非法文件名字符：`\ / : * ? " < > |`。DOI 里的 `/` 是主要肇事者，
# 统一替换成双下划线，且**可逆**（`10.1016/j.gep...` -> `10.1016__j.gep...`），
# 入口桥因此可以靠文件名反推回 DOI 做第一优先匹配。
_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|]+')
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
MAX_STAGING_FILENAME = 140


def classify_publisher_hint(doi: str | None) -> str:
    """按 DOI 前缀给一个出版商提示；未知前缀一律 ``"unknown"``。"""
    key = (doi or "").strip().lower()
    if not key:
        return "unknown"
    for prefixes, name in PUBLISHER_PREFIXES:
        if key.startswith(prefixes):
            return name
    return "unknown"


def suggested_staging_filename(doi: str) -> str:
    """把 DOI 变成 Stage-3 浏览器可直接落盘的 Windows 安全文件名。

    Stage-3 那边是外部 CLI + 浏览器插件，没法调用本项目的任何函数；文件名就是
    它唯一能稳定遵循的约定。因此这里只做「DOI 小写 → 非法字符换 ``__`` → 加
    ``.pdf``」，不掺标题、年份或任何会变的东西。
    """
    key = _CONTROL_CHARS.sub("", str(doi or "").strip().lower())
    safe = _UNSAFE_FILENAME.sub("__", key).strip(" .")
    if not safe:
        return "untitled.pdf"
    stem = safe[:MAX_STAGING_FILENAME - 4].rstrip(" .") or "untitled"
    return stem + ".pdf"


def _bib_of(row) -> dict:
    raw = row.get("bib_json")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _bib_year(bib: dict) -> int | None:
    year = bib.get("year")
    if isinstance(year, bool) or not isinstance(year, int):
        return None
    return year


def sort_unresolved(items: list) -> list:
    """稳定排序：同一出版商聚在一起，低摩擦的排在前面。

    三个键都参与比较，所以同一批数据每次导出的顺序完全一致（清单要能当证据核对）。
    """
    return sorted(items, key=lambda item: (
        _execution_rank(item.get("publisher_hint") or "unknown"),
        item.get("publisher_hint") or "unknown",
        (item.get("doi") or "").lower(),
        item.get("job_item_id") if item.get("job_item_id") is not None else 0,
    ))


def group_publishers(items: list) -> list:
    """按已排序的清单产出 ``publisher_groups``（相邻同出版商合并）。"""
    groups: list = []
    for item in items:
        hint = item.get("publisher_hint") or "unknown"
        if groups and groups[-1]["publisher_hint"] == hint:
            groups[-1]["count"] += 1
            continue
        groups.append({"publisher_hint": hint, "count": 1, "tier": publisher_tier(hint)})
    return groups


def collect_unresolved(db, job_id: int) -> dict:
    """作业里所有"尚未真正归档"的条目（内存版，不落盘）。

    过滤方向刻意反过来：只有 ``state == "SUCCESS"`` **且**磁盘上确实存在归档文件
    的条目才被排除。``FAILED`` / ``NEED_REVIEW`` / 停在 ``DOWNLOADED``/``VERIFIED``
    的、以及状态写着 SUCCESS 但文件已经不在的条目，全部留在清单里——它们才是
    用户真正还需要去浏览器里捞的那些。

    导出（写 JSON）与 GUI 的 Stage-3 面板共用这一份判定，避免两处各写一遍而慢慢
    走偏。
    """
    job = _job(db, job_id)
    library_id = job["library_id"]
    rows = db.list_unresolved_job_items(job_id=job_id)

    items = []
    success_rows = 0
    for row in rows:
        doi = row.get("doi") or None
        if row.get("state") == "SUCCESS" and _archived_path(db, library_id, doi) is not None:
            success_rows += 1
            continue
        bib = _bib_of(row)
        authors = bib.get("authors") or []
        items.append({
            "job_item_id": row.get("job_item_id"),
            "doi": doi,
            "landing_url": ("https://doi.org/%s" % doi) if doi else None,
            "publisher_hint": classify_publisher_hint(doi),
            "state": row.get("state"),
            "stage": row.get("stage"),
            "error_code": row.get("error_code"),
            "title": row.get("title"),
            "first_author_family": row.get("first_author_family"),
            "year": _bib_year(bib),
            "journal": bib.get("journal") or None,
            "authors": list(authors) if isinstance(authors, (list, tuple)) else [],
            "kind": row.get("kind"),
            "isbn": row.get("isbn"),
            "edition": row.get("edition"),
            "suggested_filename": suggested_staging_filename(doi) if doi else None,
        })

    items = sort_unresolved(items)
    groups = group_publishers(items)

    return {
        "job_id": job_id,
        "library_id": library_id,
        "total_items": len(rows),
        "unresolved_count": len(items),
        "success_rows": success_rows,
        "items": items,
        "publisher_groups": groups,
    }


def export_unresolved_manifest(db, job_id: int, output_path) -> dict:
    """导出作业里所有"尚未真正归档"的条目，供 Stage-3 浏览器兜底使用。"""
    collected = collect_unresolved(db, job_id)
    payload = {
        "schema": MANIFEST_SCHEMA,
        "generated_from": "db",
        "job_id": job_id,
        "library_id": collected["library_id"],
        "total_items": collected["total_items"],
        "unresolved_count": collected["unresolved_count"],
        "publisher_groups": collected.get("publisher_groups", []),
        "items": collected["items"],
    }
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"job_id": job_id, "library_id": collected["library_id"], "format": "unresolved",
            "path": str(path), "total_items": collected["total_items"],
            "unresolved_count": collected["unresolved_count"],
            "success_rows": collected["success_rows"],
            "publisher_groups": collected.get("publisher_groups", [])}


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
