"""DOFE → LiteratureManager 的标准交接契约（ADR-0002）。

DOFE 查清一条引文后，交给下游的**不是**裸 DOI 字符串，而是一条结构化
`BibRecord`：题名、作者、年份、刊名卷页、类型、每条字段的来源，以及这条引文
的确认裁决。下游（下载、双重校验、归档）只信任这里的事实，不再回头去解析
PDF 内嵌属性——那正是 A-32 实测里 `"River Valley"`（排版商所在地）污染作者字段的
入口。

字段权威顺序（冲突时高优先级覆盖低优先级，且来源可追溯）：

1. 外部核验结构化元数据（Crossref / Europe PMC / OpenAlex / DataCite / Semantic
   Scholar 返回的登记记录）；
2. 引文原文解析出的字段（DOFE 解析器给出的 title/author/year/journal/volume/pages）；
3. PDF 内嵌元数据——**只在前两者都缺该字段时补位**，且必须保留来源标记；
4. 缺作者进 `review` 待核实，**绝不**用 "Unknown" 之类占位字符串补齐。

本模块不联网、不落盘（除显式调用的批次读写），可安全地在任何线程使用。
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from ..validation import WorkTarget

BATCH_SCHEMA = "lm.bib_batch.v1"

CONFIRMED_STATUSES = ("confirmed", "review", "not_found")
DECIDED_BY = ("auto", "human", "llm", "direct_doi", "")
TIERS = ("A", "B", "C", "DIRECT")
KINDS = ("ARTICLE", "BOOK", "CHAPTER")

# DOFE 的 kind 写法（Crossref type / 自判结果）→ LM 规范三分类
_KIND_MAP = {
    "book": "BOOK",
    "monograph": "BOOK",
    "edited-book": "BOOK",
    "reference-book": "BOOK",
    "proceedings": "BOOK",
    "chapter": "CHAPTER",
    "book-chapter": "CHAPTER",
    "book-section": "CHAPTER",
    "book-part": "CHAPTER",
    "section": "CHAPTER",
    "article": "ARTICLE",
    "journal-article": "ARTICLE",
    "journal": "ARTICLE",
    "preprint": "ARTICLE",
    "posted-content": "ARTICLE",
    "proceedings-article": "ARTICLE",
    "conference": "ARTICLE",
    "conference-paper": "ARTICLE",
    "thesis": "ARTICLE",
    "dissertation": "ARTICLE",
    "report": "ARTICLE",
    "other": "ARTICLE",
    "": "ARTICLE",
}

# 姓氏里要剥掉的尾随标点与学位/称谓记号
_TRAILING = " \t\r\n.,;:。，、"
_HONORIFICS = {"dr", "prof", "professor", "mr", "mrs", "ms", "sir", "jr", "sr", "phd"}


@dataclass(frozen=True)
class BibRecord:
    """一条引文完成核验后的权威书目记录。

    `doi` 允许空串 / None：未确认的条目没有可信 DOI，用空值表达"没有"比编一个
    假值安全。`authors` 用元组保证不可变；为空元组表示"原始引文里没有作者"，
    而不是"作者未知"。
    """

    doi: str | None = None
    title: str = ""
    first_author_family: str | None = None
    authors: tuple = ()
    year: int | None = None
    kind: str = "ARTICLE"
    isbn: str = ""
    edition: str = ""
    journal: str = ""
    volume: str = ""
    pages: str = ""
    confirmation_status: str = "review"
    decided_by: str = ""
    source: str = ""
    tier: str = "C"
    raw_citation: str = ""

    def __post_init__(self) -> None:
        if self.confirmation_status not in CONFIRMED_STATUSES:
            raise ValueError("confirmation_status must be one of %s" % (CONFIRMED_STATUSES,))
        if self.kind not in KINDS:
            raise ValueError("kind must be one of %s" % (KINDS,))
        if self.tier not in TIERS:
            raise ValueError("tier must be one of %s" % (TIERS,))
        if self.decided_by not in DECIDED_BY:
            raise ValueError("decided_by must be one of %s" % (DECIDED_BY,))
        object.__setattr__(self, "doi", normalize_doi(self.doi))
        object.__setattr__(self, "authors", tuple(self.authors or ()))

    @property
    def is_confirmed(self) -> bool:
        return self.confirmation_status == "confirmed"

    def to_dict(self) -> dict:
        data = asdict(self)
        data["authors"] = list(self.authors)
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "BibRecord":
        if not isinstance(data, dict):
            raise ValueError("BibRecord 必须是 JSON 对象")
        allowed = {f.name for f in fields(cls)}
        clean = {k: v for k, v in data.items() if k in allowed}
        authors = clean.get("authors") or ()
        if isinstance(authors, str):
            authors = (authors,)
        clean["authors"] = tuple(str(a) for a in authors)
        year = clean.get("year")
        clean["year"] = int(year) if isinstance(year, (int, float, str)) and str(year) != "" else None
        return cls(**clean)


def normalize_doi(value) -> str | None:
    """DOI 规范化：去前缀、小写、去空白。空值保持"没有"，绝不生成占位值。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    text = re.sub(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", "", text, flags=re.I)
    return text.strip().casefold() or None


def extract_first_author_family(authors_or_str) -> str | None:
    """从常见作者表示里取第一作者姓氏；无法判断时返回 None。

    支持的输入：``"Smith, John"``、``"John Smith"``、``"Smith J."``、
    ``"Smith, J., Brown, K., & Doe, A"``、``["Smith, John", ...]``、
    ``[{"family": "Smith", "given": "John"}, ...]``（Crossref 结构）。
    绝不在缺作者时返回 ``"Unknown"`` / ``"Anon"`` 之类的编造值。
    """
    first = _first_author_token(authors_or_str)
    if not first:
        return None

    # Crossref 结构：family 优先，其次整条 name
    if isinstance(first, dict):
        for key in ("family", "surname", "last", "name", "literal"):
            value = first.get(key)
            if isinstance(value, str) and value.strip():
                return _clean_family(value)
        return None

    text = _clean_family(str(first))
    if not text:
        return None
    if "," in text:
        # "Smith, John" / "Smith, J." → 逗号前是姓
        head = _clean_family(text.split(",", 1)[0])
        if head and " " in head:
            # Vancouver 体例是「姓 缩写, 姓 缩写」：逗号前是 "Smith AB"，姓仍是首段。
            parts = [p for p in re.split(r"\s+", head) if p]
            if len(parts) >= 2 and _looks_initials(parts[-1]):
                return _clean_family(parts[0]) or None
        return head or None
    tokens = [t for t in re.split(r"\s+", text) if t]
    if not tokens:
        return None
    # "John Smith" → 末位是姓；"Smith J." / "Smith AB" → 末段是缩写，首段才是姓
    if len(tokens) >= 2 and _looks_initials(tokens[-1]):
        return _clean_family(tokens[0]) or None
    return _clean_family(tokens[-1]) or None


def _looks_initials(token: str) -> bool:
    """末段是不是「名缩写」而不是姓。

    只认两种：全大写缩写（``J`` / ``AB`` / ``J.R.``），或带点的单字母（``j.``）。
    不能宽松到「大写开头就算」——``Li Wu``、``Jane Doe`` 的末段都以大写开头，
    那样会把姓认成名字的第一段。
    """
    letters = token.replace(".", "").replace(" ", "")
    if not letters or not letters.isalpha() or len(letters) > 4:
        return False
    if letters.isupper():
        return True
    return token.endswith(".") and len(letters) == 1


def _clean_family(text: str) -> str:
    value = unicodedata.normalize("NFC", str(text or "")).strip().strip(_TRAILING)
    value = value.strip("*†‡§¶")
    if not value:
        return ""
    if value.casefold().strip(".") in _HONORIFICS:
        return ""
    return value


def _first_author_token(authors_or_str):
    if authors_or_str is None:
        return None
    if isinstance(authors_or_str, str):
        text = authors_or_str.strip()
        return text or None
    if isinstance(authors_or_str, dict):
        return authors_or_str
    if isinstance(authors_or_str, (list, tuple)):
        for item in authors_or_str:
            if isinstance(item, dict):
                return item
            if isinstance(item, str) and item.strip():
                return item
        return None
    return str(authors_or_str).strip() or None


def map_dofe_kind(kind) -> str:
    """DOFE / Crossref 的文献类型 → LM 的 ``ARTICLE`` / ``BOOK`` / ``CHAPTER``。"""
    key = str(kind or "").strip().casefold()
    if key in _KIND_MAP:
        return _KIND_MAP[key]
    if "chapter" in key or "section" in key:
        return "CHAPTER"
    if "book" in key or "monograph" in key:
        return "BOOK"
    return "ARTICLE"


def _tidy(value) -> str:
    return str(value or "").strip()


def _author_strings(candidate: dict) -> tuple:
    """候选记录里的作者列表（Crossref ``author``/``authors``/``creators`` 都已归一）。"""
    raw = candidate.get("authors") or candidate.get("author") or ()
    if isinstance(raw, str):
        raw = [raw]
    out = []
    for item in raw if isinstance(raw, (list, tuple)) else []:
        if isinstance(item, dict):
            family = item.get("family") or item.get("last") or item.get("name")
            given = item.get("given")
            if isinstance(family, str) and family.strip():
                out.append(("%s, %s" % (family.strip(), given.strip())) if isinstance(given, str)
                           and given.strip() else family.strip())
            elif isinstance(item.get("literal"), str):
                out.append(item["literal"].strip())
        elif isinstance(item, str) and item.strip():
            out.append(item.strip())
    return tuple(out)


def _candidate_for(entry, doi: str | None) -> dict:
    if not doi:
        return {}
    wanted = normalize_doi(doi)
    for cand in getattr(entry, "candidates", None) or []:
        if isinstance(cand, dict) and normalize_doi(cand.get("doi")) == wanted:
            return cand
    return {}


def _status_of(entry) -> str:
    status = str(getattr(entry, "status", "") or "")
    if status in ("AUTO_CONFIRMED", "MANUAL_CONFIRMED"):
        return "confirmed"
    if status == "NOT_FOUND":
        return "not_found"
    return "review"


def _decided_by_of(entry, doi: str | None, ref) -> str:
    explicit = str(getattr(entry, "decided_by", "") or "")
    if explicit in ("human", "llm"):
        return explicit
    if doi:
        embedded = [normalize_doi(x) for x in (getattr(ref, "embedded_dois", None) or [])]
        if normalize_doi(doi) in embedded:
            return "direct_doi"
    status = str(getattr(entry, "status", "") or "")
    if status == "AUTO_CONFIRMED":
        return "auto"
    if explicit == "auto":
        return "auto"
    return ""


def _tier_of(entry, decided_by: str) -> str:
    """结果侧的可检索分级：A 自动确认 / B 人工或模型裁决 / C 未定 / DIRECT 引文自带。

    注意与 `doi_pdf_source` 的 PDF 侧 A/B/C（题名来源质量）不是同一回事：这里
    描述的是"这条引文最后靠什么被确认"，供 V2-T2 的流水线统计与报告使用。
    """
    if decided_by == "direct_doi":
        return "DIRECT"
    status = str(getattr(entry, "status", "") or "")
    if status == "AUTO_CONFIRMED":
        return "A"
    if status == "MANUAL_CONFIRMED":
        return "B"
    return "C"


def entry_to_bib_record(entry) -> BibRecord:
    """单条会话条目 → `BibRecord`。字段来源按 ADR-0002 的顺序取值。"""
    ref = getattr(entry, "ref", None)
    result = getattr(entry, "result", None)
    doi = normalize_doi(getattr(entry, "doi", "") or getattr(result, "doi", ""))
    candidate = _candidate_for(entry, doi)
    status = _status_of(entry)
    decided_by = _decided_by_of(entry, doi, ref)

    candidate_title = _tidy(candidate.get("title"))
    matched_title = _tidy(getattr(result, "matched_title", "")) if result else ""
    parsed_title = _tidy(getattr(ref, "title", "")) if ref else ""
    title = candidate_title or matched_title or parsed_title

    authors = _author_strings(candidate)
    first_family = extract_first_author_family(authors) if authors else None
    if not first_family and ref is not None:
        first_family = extract_first_author_family(getattr(ref, "author", ""))
        if authors:
            pass
        elif first_family:
            authors = (_tidy(getattr(ref, "author", "")),) if _tidy(getattr(ref, "author", "")) else ()

    year = candidate.get("year") if isinstance(candidate.get("year"), int) else None
    if year is None and ref is not None and isinstance(getattr(ref, "year", None), int):
        year = ref.year

    return BibRecord(
        doi=doi,
        title=title,
        first_author_family=first_family,
        authors=authors,
        year=year,
        kind=map_dofe_kind(getattr(ref, "kind", "") if ref else candidate.get("kind")),
        isbn=_tidy(candidate.get("isbn")),
        edition=_tidy(candidate.get("edition")),
        journal=_tidy(candidate.get("venue")) or _tidy(getattr(ref, "journal", "") if ref else ""),
        volume=_tidy(candidate.get("volume")) or _tidy(getattr(ref, "volume", "") if ref else ""),
        pages=_tidy(candidate.get("page")) or _tidy(getattr(ref, "pages", "") if ref else ""),
        confirmation_status=status,
        decided_by=decided_by,
        source=_tidy(getattr(result, "source", "")) if result else "",
        tier=_tier_of(entry, decided_by),
        raw_citation=_tidy(getattr(ref, "raw", "") if ref else ""),
    )


def session_to_bib_records(session, *, only_confirmed: bool = False) -> list:
    """把一个 DOFE `Session` 摊平成 `BibRecord` 列表（保持原顺序）。

    ``only_confirmed=True`` 只保留可进入下载归档的条目（`confirmed`）；被用户
    标记 skip 的条目一律不导出——那是明确的排除决定，不该悄悄混进下游。
    """
    records = []
    for entry in getattr(session, "entries", None) or []:
        if getattr(entry, "skip", False):
            continue
        record = entry_to_bib_record(entry)
        if only_confirmed and not record.is_confirmed:
            continue
        records.append(record)
    return records


def bib_record_to_work_target(record: BibRecord) -> WorkTarget:
    """`BibRecord` → M3/M4 的 `WorkTarget`（下载与双重校验的输入）。

    空 DOI 传 None：WorkTarget 用 None 表达"无 DOI"，空串会被当成一个真值参与
    比对。kind 已在 BibRecord 里规范化过，这里再兜一次底。
    """
    kind = record.kind if record.kind in KINDS else map_dofe_kind(record.kind)
    return WorkTarget(
        doi=record.doi or None,
        title=record.title or None,
        first_author_family=record.first_author_family or None,
        year=record.year,
        kind=kind,
        isbn=record.isbn or None,
        edition=record.edition or None,
    )


def save_bib_batch(records, path) -> Path:
    """把一批 `BibRecord` 写成规范化 JSON（版本标记 ``lm.bib_batch.v1``）。

    先写临时文件再替换：中途失败不会留下半截批次文件给下游读到。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema": BATCH_SCHEMA,
        "count": len(list(records)),
        "records": [r.to_dict() if isinstance(r, BibRecord) else BibRecord.from_dict(r).to_dict()
                    for r in records],
    }
    staging = target.with_name(target.name + ".tmp")
    staging.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8", newline="\n")
    staging.replace(target)
    return target


def load_bib_batch(path) -> list:
    """读回 `save_bib_batch` 写的批次；schema 不符直接报错，不做猜测性兼容。"""
    target = Path(path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("批次文件根节点须为对象")
    if raw.get("schema") != BATCH_SCHEMA:
        raise ValueError("批次版本不受支持：%r（期望 %s）" % (raw.get("schema"), BATCH_SCHEMA))
    records = raw.get("records")
    if not isinstance(records, list):
        raise ValueError("批次缺少 records 列表")
    return [BibRecord.from_dict(item) for item in records]
