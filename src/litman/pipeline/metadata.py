"""元数据权威顺序（ADR-0002）：`BibRecord` 优先，PDF 内嵌属性只补空位。

这条规则的存在理由是一个实测事故：A-32 里 PDF 的 `/Author` 是排版商所在地
``"River Valley"``，一旦让它参与作者字段，文件就会被归进 ``Ri/`` 目录，且这个
错误会顺着命名、目录分类一路传下去，事后极难发现。

因此：

1. 已核验 `BibRecord` 的字段永远优先——它是 Crossref/Europe PMC/OpenAlex 等注册
   机构返回的结构化事实，或人工/模型明确裁决过的结果；
2. 只有当 `BibRecord` 的某个字段确实为空时，才允许 PDF 内嵌元数据补位，并在
   `bib_payload["metadata_source"]` 里标注；
3. 两者都没有作者时，`first_author_family` 保持 ``None``。**绝不**用
   ``"Unknown"`` / ``"Anon"`` 之类占位串把它"补齐"——那会造出一个假作者，
   并且让归档命名误以为可以继续。
"""

from __future__ import annotations

from ..discovery.bib_record import (external_ids_for_db, extract_first_author_family,
                                    map_dofe_kind)
from ..validation import WorkTarget

KINDS = ("ARTICLE", "BOOK", "CHAPTER")

# PDF 元数据里可以安全用作补位的键。刻意不含 creationDate / producer 这类
# 与书目无关、却常常被误当成出版信息的字段。
_PDF_FIELDS = ("title", "author")


def _tidy(value) -> str:
    return str(value or "").strip()


def _opt(record, name: str) -> str:
    """按属性名取一个"可能不存在"的字段。

    ``resolve_work_target`` 也接受鸭子类型的记录（老的 ``SimpleNamespace`` 测试
    替身就是如此），所以 Wave 35A 的新字段一律走 ``getattr`` 兜底，绝不让一个
    缺字段的替身把整条归档链掀翻。
    """
    return _tidy(getattr(record, name, ""))


def _db_external_ids(record) -> dict:
    """``works.external_ids_json`` 的形状；记录没带这个能力时按平台名换算。"""
    method = getattr(record, "db_external_ids", None)
    if callable(method):
        try:
            return dict(method() or {})
        except (TypeError, ValueError):  # pragma: no cover - 只会发生在坏替身上
            return {}
    return external_ids_for_db(getattr(record, "external_ids", ()) or ())


def _pdf_year(pdf_metadata: dict) -> int | None:
    raw = pdf_metadata.get("year")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    text = _tidy(raw)
    if text.isdigit() and len(text) == 4:
        return int(text)
    return None


def resolve_work_target(record, *, pdf_metadata: dict | None = None):
    """把一条 `BibRecord` 落成 `(WorkTarget, bib_payload)`。

    返回的 ``bib_payload`` 是给 ``db.upsert_work(bib=...)`` 的溯源负载：
    ``metadata_source`` 说明这次到底用了哪一层，其余字段原样带过去，方便日后
    审计一条记录为什么被归到那个目录。
    """
    pdf = dict(pdf_metadata or {})

    title = _tidy(record.title)
    author = _tidy(record.first_author_family) or None
    year = record.year if isinstance(record.year, int) else None

    used_pdf = False
    if not title:
        fallback_title = _tidy(pdf.get("title"))
        if fallback_title:
            title = fallback_title
            used_pdf = True
    if not author:
        # 只有在 BibRecord 完全没有作者时才看 PDF —— 且不会反向覆盖已有值。
        fallback_author = extract_first_author_family(pdf.get("author"))
        if fallback_author:
            author = fallback_author
            used_pdf = True
    if year is None:
        fallback_year = _pdf_year(pdf)
        if fallback_year is not None:
            year = fallback_year
            used_pdf = True

    kind = record.kind if record.kind in KINDS else map_dofe_kind(record.kind)
    target = WorkTarget(
        doi=record.doi or None,
        title=title or None,
        first_author_family=author,
        year=year,
        kind=kind,
        isbn=_tidy(record.isbn) or None,
        edition=_tidy(record.edition) or None,
        # 期刊/卷/页码：OCR 漏了年份时，这三项是"不是同名文章"的独立证据。
        # 只透传记录里真实存在的值，缺省 None（identity 侧据此判定"没这项证据"）。
        journal=_tidy(record.journal) or None,
        volume=_tidy(record.volume) or None,
        pages=_tidy(record.pages) or None,
        # 学位授予单位：中文硕博论文没有刊名，校名是等价的 venue 证据（Wave 35A）。
        institution=_opt(record, "institution") or None,
    )
    bib_payload = {
        "authors": list(record.authors),
        "journal": _tidy(record.journal),
        "volume": _tidy(record.volume),
        "issue": _opt(record, "issue"),
        "pages": _tidy(record.pages),
        "decided_by": _tidy(record.decided_by),
        "discovery_source": _tidy(record.source),
        "tier": _tidy(record.tier),
        "confirmation_status": _tidy(record.confirmation_status),
        "raw_citation": _tidy(record.raw_citation),
        "metadata_source": "pdf_fallback" if used_pdf else "bib_record",
        # ---- Wave 35A：无 DOI 中文文献的溯源字段 ------------------------
        # ``external_ids`` 换成库里的列键（``cnki_id`` / ``vip_id`` …）：
        # ``works.external_ids_json`` 与 Stage-3 清单都按这一套读。
        "external_ids": _db_external_ids(record),
        "work_key": _opt(record, "work_key"),
        "source_url": _opt(record, "source_url"),
        "doc_type": _opt(record, "doc_type"),
        "degree": _opt(record, "degree"),
        "institution": _opt(record, "institution"),
        "language": _opt(record, "language"),
        "year": year,
    }
    return target, bib_payload
