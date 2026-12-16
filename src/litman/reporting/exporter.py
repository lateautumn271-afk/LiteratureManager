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

from ..acquisition.cnki_parser import is_cn_journal_doi
from ..acquisition.sources import sanitize_url
from ..db import database as db_keys
from ..validation.identity import has_cjk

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
    """按 DOI 前缀给一个出版商提示；中国期刊 / 知网 DOI 归 ``"cnki"``。"""
    key = (doi or "").strip().lower()
    if not key:
        return "unknown"
    if is_cn_journal_doi(key):
        return "cnki"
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


#: External-id key → the publisher hint it implies. A Chinese work may carry no
#: DOI and no landing URL at all, and the Stage-3 prompt groups by publisher, so
#: the id itself has to be able to say "this one is CNKI".
#:
#: 两套键名并存是**故意的**：``BibRecord.external_ids``（Wave 35A 起）用平台名
#: ``cnki`` / ``wanfang`` / ``cqvip`` / …，而 ``works.external_ids_json`` 的列键是
#: ``cnki_id`` / ``wanfang_id`` / ``vip_id`` / …。同一个号在两条路径上叫两个名字，
#: 出口桥两边都得认，否则"题录导入的中文条目"和"库里已有的中文条目"会被分到
#: 两个出版商组里去。
EXTERNAL_ID_PUBLISHER = (
    ("cnki", "cnki"),
    ("cnki_id", "cnki"),
    ("wanfang", "wanfang"),
    ("wanfang_id", "wanfang"),
    ("cqvip", "vip"),
    ("vip_id", "vip"),
    ("ncpssd", "ncpssd"),
    ("ncpssd_id", "ncpssd"),
    ("pubscholar", "pubscholar"),
    ("pubscholar_id", "pubscholar"),
    ("cstr", "chinaxiv"),
)

#: Host fragments that identify a Chinese platform from its landing URL.
_PLATFORM_HOSTS = (
    ("cnki.net", "cnki"),
    ("cnki.com.cn", "cnki"),
    ("wanfangdata.com.cn", "wanfang"),
    ("cqvip.com", "vip"),
    ("chinaxiv.org", "chinaxiv"),
    ("cstr.cn", "chinaxiv"),
)


def _platform_from_url(url: str | None) -> str:
    text = str(url or "").strip().lower()
    if not text:
        return ""
    for fragment, name in _PLATFORM_HOSTS:
        if fragment in text:
            return name
    return ""


def work_key_filename(key: str) -> str:
    """Deterministic staging name for a non-DOI ``work_key``.

    ``fp:0a1b…`` → ``fp__0a1b….pdf`` and ``cstr:32123.14.abc`` →
    ``cstr__32123.14.abc.pdf``: the same reversible ``__`` convention DOI names
    use, so the entry bridge can map the file straight back to its candidate.
    """
    return suggested_staging_filename(key)


def publisher_hint_for(*, doi: str | None, external_ids: dict | None,
                       landing_url: str | None = None, title: str | None = None,
                       language: str | None = None) -> str:
    """Best publisher hint for an unresolved item, DOI first then Chinese ids.

    The hint only decides execution *order* and grouping in the Stage-3 prompt;
    it never decides whether a download is legal or allowed. 中文条目（有中文题名
    或语言标 zh）且没有明确外文出版商线索时归 ``"cnki"``（Wave 56A）。
    """
    hint = classify_publisher_hint(doi)
    if hint != "unknown":
        return hint
    for key, name in EXTERNAL_ID_PUBLISHER:
        if str((external_ids or {}).get(key) or "").strip():
            return name
    from_url = _platform_from_url(landing_url)
    if from_url:
        return from_url
    if str(language or "").strip().casefold().startswith("zh") or has_cjk(title):
        return "cnki"
    return "unknown"


def _bib_of(row) -> dict:
    raw = row.get("bib_json")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _external_ids_of(row, bib: dict) -> dict:
    """Merged ``external_ids`` for one item: work column first, bib second.

    ``works.external_ids_json`` is the authoritative store; ``bib`` may carry the
    same dict from the adoption stage (``Identity.bib()``). Column wins, bib fills
    gaps, and empty values are dropped so the manifest stays tidy.
    """
    merged: dict = {}
    for source in (bib.get("external_ids"), row.get("external_ids_json")):
        parsed = source
        if isinstance(source, str):
            try:
                parsed = json.loads(source)
            except (TypeError, ValueError):
                parsed = None
        if not isinstance(parsed, dict):
            continue
        for key, value in parsed.items():
            text = str(value or "").strip()
            if text:
                merged[str(key)] = text
    return merged


#: ``job_items.doi_key`` prefixes that are *not* a DOI (Wave 15). Defined once in
#: the database layer; re-exported here because the manifest bridge is what most
#: callers import from.
WORK_KEY_PREFIXES = db_keys.WORK_KEY_PREFIXES

_is_work_key = db_keys.is_work_key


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

    V3.6 Wave 25：``SKIPPED`` 是**用户主动放弃**的条目（Stage-3 待补齐列表里的
    「移除」/「清空未完成」）。它与 ``SUCCESS`` 一样被排除，但要单独计数——
    "10 条里 7 条拿到、3 条我决定不要了"和"10 条里 7 条拿到"是两种不同的收尾，
    报告必须能说出是哪种。数据库里的行、``error_code``、``stage`` 都原样保留，
    所以这仍然是可逆的：用户随时可以在数据库层把它们改回未完成。

    导出（写 JSON）与 GUI 的 Stage-3 面板共用这一份判定，避免两处各写一遍而慢慢
    走偏。
    """
    job = _job(db, job_id)
    library_id = job["library_id"]
    rows = db.list_unresolved_job_items(job_id=job_id)

    items = []
    success_rows = 0
    skipped_rows = 0
    for row in rows:
        if row.get("state") == "SKIPPED":
            skipped_rows += 1
            continue
        key = str(row.get("doi") or "").strip()
        doi = key if key and not _is_work_key(key) else None
        if row.get("state") == "SUCCESS" and _archived_path(db, library_id, key) is not None:
            success_rows += 1
            continue
        bib = _bib_of(row)
        authors = bib.get("authors") or []
        external_ids = _external_ids_of(row, bib)
        # Wave 35A：中文条目自己带着详情页（``source_url``），它比"由 DOI 推出
        # 的 doi.org 链接"精确得多——知网独家条目根本没有 DOI 可推。
        landing_url = (str(bib.get("source_url") or bib.get("landing_url")
                           or bib.get("cnki_url") or "").strip() or None)
        if landing_url is None and doi:
            landing_url = "https://doi.org/%s" % doi
        row_language = row.get("language") or bib.get("language") or None
        items.append({
            "job_item_id": row.get("job_item_id"),
            "doi": doi,
            # The namespaced identity (``fp:…`` / ``cstr:…``) — equal to the DOI
            # for a normal work, the only identity for a Chinese one.
            "work_key": key or None,
            "external_ids": external_ids,
            "landing_url": landing_url,
            "publisher_hint": publisher_hint_for(
                doi=doi, external_ids=external_ids, landing_url=landing_url,
                title=row.get("title") or bib.get("title"),
                language=row_language),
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
            # Wave 35A：中文侧的细类与学位信息。Stage-3 的知网 CDP 与人工下载都
            # 需要"这是硕士还是博士、授予单位是谁"，否则归档命名没法核对。
            "doc_type": bib.get("doc_type") or None,
            "degree": bib.get("degree") or None,
            "institution": bib.get("institution") or None,
            "issue": bib.get("issue") or None,
            "source_url": landing_url,
            "language": row.get("language") or bib.get("language") or None,
            "suggested_filename": (suggested_staging_filename(doi) if doi
                                   else work_key_filename(key) if key else None),
        })

    items = sort_unresolved(items)
    groups = group_publishers(items)

    return {
        "job_id": job_id,
        "library_id": library_id,
        "total_items": len(rows),
        "unresolved_count": len(items),
        "success_rows": success_rows,
        "skipped_rows": skipped_rows,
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
        "skipped_rows": collected.get("skipped_rows", 0),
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
            "skipped_rows": collected.get("skipped_rows", 0),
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


def _archived_path(db, library_id: str, key: str | None) -> str | None:
    """Archived ``rel_path`` for a work key (DOI, ``fp:…``, ``cstr:…``), if any."""
    if not key:
        return None
    lookup = getattr(db, "get_work_by_key", None)
    work = lookup(key) if callable(lookup) else None
    if work is None and not _is_work_key(key):
        work = db.get_work_by_doi(key)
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
