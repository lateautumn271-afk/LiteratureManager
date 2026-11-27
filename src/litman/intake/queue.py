"""分发与 5 个产物（QUEUE_SCHEMA 冻结）。

分发优先级（逐 item 短路）：``INVALID`` → ``DUP_IN_BATCH`` → ``DUP_IN_HISTORY``
→ ``ACCEPTED``。

语义纪律：
- ``authoritative`` 顶层与每条 item 恒 false；
- ``DUP_IN_HISTORY`` 只表示"键命中**未核实**的历史记录"，不是"已下载/可跳过"；
- ``pending_dois.txt`` 是集合运算，历史命中**不减少**待处理集合；
- ``duplicate_report.tsv`` 只有 ``first_seen_item_id``，没有任何时间字段。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from . import guard

SCHEMA_VERSION = "1.0.0"
DISPOSITION_ORDER = ("INVALID", "DUP_IN_BATCH", "DUP_IN_HISTORY", "ACCEPTED")
PENDING_DISPOSITIONS = ("ACCEPTED", "DUP_IN_HISTORY")
EXCLUDED_DISPOSITIONS = ("DUP_IN_BATCH", "INVALID")

QUEUE_JSON = "queue.json"
PENDING_TXT = "pending_dois.txt"
INVALID_TSV = "invalid.tsv"
DUPLICATE_TSV = "duplicate_report.tsv"
RUN_META = "run_meta.json"

COMPARED_PRODUCTS = (QUEUE_JSON, PENDING_TXT, INVALID_TSV, DUPLICATE_TSV)
PRODUCTS = COMPARED_PRODUCTS + (RUN_META,)

INVALID_HEADER = ("item_id", "source_file", "line_no", "reason_code", "raw")
DUPLICATE_HEADER = ("item_id", "key", "disposition", "first_seen_kind", "first_seen_item_id")

# R02-3：比较产物里不得出现任何时间形态
TIMESTAMP_PATTERNS = (
    re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"),
    re.compile(r"\d{2}:\d{2}:\d{2}"),
)


@dataclass
class QueueResult:
    doc: dict
    items: list[dict]
    pending: list[str]
    invalid_rows: list[tuple]
    duplicate_rows: list[tuple]
    stats: dict


def build(corpus, history) -> QueueResult:
    """把候选分发成 item，并算出全部统计与导出。"""
    items: list[dict] = []
    first_seen: dict[str, str] = {}
    invalid_rows: list[tuple] = []
    duplicate_rows: list[tuple] = []
    counts = {name: 0 for name in DISPOSITION_ORDER}

    for candidate in corpus.candidates:
        key = candidate.key
        if key is None:
            disposition = "INVALID"
            first_seen_item_id = None
        elif key in first_seen:
            disposition = "DUP_IN_BATCH"
            first_seen_item_id = first_seen[key]
        elif key in history.keys:
            disposition = "DUP_IN_HISTORY"
            first_seen_item_id = "history:l%04d" % history.keys[key]
        else:
            disposition = "ACCEPTED"
            first_seen_item_id = None

        # 首次携带该键的 item（与它自身的 disposition 无关）。
        if key is not None and key not in first_seen:
            first_seen[key] = candidate.item_id

        counts[disposition] += 1
        item = {
            "item_id": candidate.item_id,
            "source_file": candidate.source_file,
            "line_no": candidate.line_no,
            "raw": candidate.raw,
            "key": key,
            "disposition": disposition,
            "reason_code": candidate.reason_code,
            "first_seen_item_id": first_seen_item_id,
            "authoritative": False,
            "history_verified": False,
            "skippable": False,
            "flags": list(candidate.flags),
        }
        items.append(item)

        if disposition == "INVALID":
            invalid_rows.append(
                (
                    item["item_id"],
                    item["source_file"],
                    item["line_no"],
                    item["reason_code"],
                    item["raw"],
                )
            )
        elif disposition in ("DUP_IN_BATCH", "DUP_IN_HISTORY"):
            duplicate_rows.append(
                (
                    item["item_id"],
                    item["key"],
                    item["disposition"],
                    "batch" if disposition == "DUP_IN_BATCH" else "history",
                    item["first_seen_item_id"],
                )
            )

    # 集合运算 + 码点升序：历史命中不减少集合，DUP_IN_BATCH / INVALID 不进（R03-3/R03-4）。
    pending = sorted({item["key"] for item in items if item["disposition"] in PENDING_DISPOSITIONS})

    stats = {
        "files": len(corpus.files),
        "lines": corpus.lines,
        "lines_blank": corpus.lines_blank,
        "lines_without_doi": corpus.lines_without_doi,
        "items": len(items),
        "accepted": counts["ACCEPTED"],
        "dup_in_batch": counts["DUP_IN_BATCH"],
        "dup_in_history": counts["DUP_IN_HISTORY"],
        "invalid": counts["INVALID"],
        "unique_pending": len(pending),
        "history_lines": history.lines,
        "history_keys": history.key_count,
        "history_lines_ignored": history.lines_ignored,
        "files_undecodable": corpus.files_undecodable,
    }

    doc = {
        "schema_version": SCHEMA_VERSION,
        "authoritative": False,
        "policy": {
            "history_is_unverified": True,
            "pending_includes": list(PENDING_DISPOSITIONS),
            "pending_excludes": list(EXCLUDED_DISPOSITIONS),
            "disposition_order": list(DISPOSITION_ORDER),
        },
        "stats": stats,
        "items": items,
    }
    return QueueResult(doc, items, pending, invalid_rows, duplicate_rows, stats)


# --- 序列化 ---------------------------------------------------------------------
def _tsv_field(value) -> str:
    text = str(value)
    text = text.replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "").replace("\n", "")
    return text


def render_queue(result: QueueResult) -> str:
    return json.dumps(result.doc, ensure_ascii=False, indent=2) + "\n"


def render_pending(result: QueueResult) -> str:
    # An empty pending set (every item rejected) renders as a zero-byte file;
    # a non-empty set always ends with exactly one newline. Addendum A-2.
    return "".join(key + "\n" for key in result.pending)


def render_invalid(result: QueueResult) -> str:
    lines = ["\t".join(INVALID_HEADER)]
    for row in sorted(result.invalid_rows, key=lambda r: r[0]):
        lines.append("\t".join(_tsv_field(value) for value in row))
    return "\n".join(lines) + "\n"


def render_duplicate(result: QueueResult) -> str:
    lines = ["\t".join(DUPLICATE_HEADER)]
    for row in sorted(result.duplicate_rows, key=lambda r: r[0]):
        lines.append("\t".join(_tsv_field(value) for value in row))
    return "\n".join(lines) + "\n"


def render_meta(meta: dict) -> str:
    return json.dumps(meta, ensure_ascii=False, indent=2) + "\n"


def timestamp_hits(text: str) -> list[str]:
    """R02-3：比较产物里不得命中任何时间形态。"""
    return [pattern.pattern for pattern in TIMESTAMP_PATTERNS if pattern.search(text)]


def hygiene_problems(text: str, *, allow_empty: bool = False) -> list[str]:
    """R02-5：UTF-8 无 BOM、LF、末尾单换行、无行尾空白。

    ``allow_empty`` 只对 ``pending_dois.txt`` 开（空集合 → 0 字节，A-2 已冻结）；
    其余 4 个产物恒非空（JSON 对象 / 有表头的 TSV），空串一律判 ``empty product``。
    旧实现在 ``text == ""`` 时靠真值性**全局**短路了"缺末尾换行"的判定，
    等于给全部 5 个产物开了豁免（见 ``PS002_ERRATA.md B-3``）。
    """
    problems = []
    if text.startswith("\ufeff"):
        problems.append("BOM")
    if "\r" in text:
        problems.append("CR present")
    if text == "":
        if not allow_empty:
            problems.append("empty product")
    elif not text.endswith("\n"):
        problems.append("missing trailing newline")
    if text.endswith("\n\n"):
        problems.append("more than one trailing newline")
    for number, line in enumerate(text.split("\n"), start=1):
        if line != line.rstrip():
            problems.append("trailing whitespace on line %d" % number)
            break
    return problems


def assert_pending_export(text: str, pending: list[str]) -> None:
    """B-3 不变式（写盘前）：``pending_dois.txt`` 为空串 **当且仅当** 待处理集合为空。

    二者任一不等 → ``E_PRODUCT_HYGIENE``：0 字节的 pending 若并非"集合为空"，
    下游会拿到一个"通过卫生检查"却丢了内容的产物。
    """
    if (text == "") != (not pending):
        raise guard.GuardError(
            "E_PRODUCT_HYGIENE",
            "%s: empty-text/pending-set mismatch (text=%d bytes, pending=%d keys)"
            % (PENDING_TXT, len(text), len(pending)),
        )


def write_products(out_dir, texts: dict[str, str], out_parts) -> None:
    """写 5 个产物；每个目标写盘前都做一次越界/reparse 判定。"""
    if set(texts) != set(PRODUCTS):
        raise guard.GuardError(
            "E_PRODUCT_SET", "expected exactly %r, got %r" % (sorted(PRODUCTS), sorted(texts))
        )
    root = Path(str(out_dir))
    for name in PRODUCTS:
        text = texts[name]
        problems = hygiene_problems(text, allow_empty=(name == PENDING_TXT))
        if problems:
            raise guard.GuardError("E_PRODUCT_HYGIENE", "%s: %s" % (name, ", ".join(problems)))
        target = root / name
        guard.validate_write_target(target, out_parts)
        target.write_bytes(text.encode("utf-8"))
