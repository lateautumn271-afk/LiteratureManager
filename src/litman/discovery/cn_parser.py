"""中文题录与 GB/T 7714 引文的解析内核（V4.0 Wave 35A）。

**为什么单独一个模块。** DOFE_v6 的整套语法是为英文引文写的：它按 `,` 切作者、
按空格切词、靠 "et al." 判截断。中文题录里这些前提一条都不成立——作者用 `，`
或 `;` 分隔、题名内部没有空格、`[J]`/`[D]`/`[M]` 这类**文献类型标识符**才是唯一
可靠的分段锚点。把中文逻辑塞进 DOFE 会让英文链路一起承担回归风险，所以这里
独立成一层：**纯标准库、零第三方依赖、不联网、不落盘**，只做"文本 → `BibRecord`"。

五种输入，同一套出口：

============  ============================================  ==================
格式          识别特征                                       可信度
============  ============================================  ==================
RefWorks      ``RT `` / ``T1 `` / ``ER`` 多行块              结构化，可直接确认
RIS           ``TY  - `` … ``ER  - ``                      结构化，可直接确认
EndNote       ``%0 `` / ``%T ``                             结构化，可直接确认
NoteExpress   ``{Reference Type}:``                          结构化，可直接确认
GB/T 7714     ``…[J]. 刊名, 2024, 45(3): 12-25.``           人写的，需复核
============  ============================================  ==================

前四种是**平台导出**的机器格式，字段边界由平台保证，所以只要能凑齐
"题名 + 作者 + 年份"（或带 DOI / 平台标识）就产出 ``confirmed``：这是数据本身的
可信度，不是我们的推断。第五种是人在论文末尾手打的引文，没有权威源复核之前
一律 ``review``，交给人或 M2 的中文 OA 源去核。

**中文姓名的处理口径**：`first_author_family` 对中文存**整个姓名**（``"张三"``），
不存单字姓。归档目录靠 ``archive.zh_pinyin`` 把 ``张`` 折算成 ``Zh``，文件名要
的是完整姓名；而身份核验那边真正起作用的是"两个汉字以上"这个长度约束
（见 :mod:`litman.validation.identity` 的 ``cn_author_hit``）。
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .bib_record import (BibRecord, extract_first_author_family, normalize_doi,
                         normalize_external_ids)

__all__ = [
    "BIB_EXPORT_FORMATS",
    "detect_bib_format",
    "has_cjk",
    "is_chinese_citation",
    "parse_bib_export",
    "parse_bib_export_text",
    "parse_gb7714_entry",
    "parse_gb7714_text",
    "split_bilingual_citations",
]

#: ``detect_bib_format`` 可能返回的格式名（``""`` 表示"不是题录导出"）。
BIB_EXPORT_FORMATS = ("refworks", "ris", "endnote", "noterexpress")

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
#: 连续两个汉字才算"这行是中文的"。单个汉字可能是英文引文里的"中"字误伤。
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def has_cjk(text) -> bool:
    """文本里有没有汉字（单字即算）。"""
    return bool(_CJK_CHAR_RE.search(str(text or "")))


def is_chinese_citation(text) -> bool:
    """这一行引文该走中文解析器吗（连续两个汉字以上）。"""
    return bool(_CJK_RUN_RE.search(str(text or "")))


# --------------------------------------------------------------------------- #
# 格式识别
# --------------------------------------------------------------------------- #
_NOTE_EXPRESS_RE = re.compile(r"^\s*\{\s*Reference Type\s*\}\s*:", re.I | re.M)
_RIS_TAG_RE = re.compile(r"^\s*TY\s{1,4}-\s*\S", re.M)
_RIS_END_RE = re.compile(r"^\s*ER\s{1,4}-", re.M)
_ENW_TAG_RE = re.compile(r"^\s*%0\s+\S", re.M)
_REFWORKS_TAG_RE = re.compile(r"^\s*(?:RT|T1|A1|JF|YR)\s+\S", re.M)
_REFWORKS_END_RE = re.compile(r"^\s*ER\s*$", re.M)


def detect_bib_format(text) -> str:
    """按**内容**认格式，不看扩展名（用户手里的 `.txt` 什么都可能是）。

    顺序是刻意的：NoteExpress 的 ``{Reference Type}:`` 最独特，先认它；RIS
    要求 ``TY`` 与 ``ER`` 同时出现，避免把正文里单独一行 ``TY -`` 误判；RefWorks
    要 ``RT``/``T1``/``A1`` 之一加一个独立的 ``ER`` 行。
    """
    body = str(text or "")
    if not body.strip():
        return ""
    if _NOTE_EXPRESS_RE.search(body):
        return "noterexpress"
    if _RIS_TAG_RE.search(body) and _RIS_END_RE.search(body):
        return "ris"
    if _ENW_TAG_RE.search(body):
        return "endnote"
    if _REFWORKS_TAG_RE.search(body) and _REFWORKS_END_RE.search(body):
        return "refworks"
    return ""


# --------------------------------------------------------------------------- #
# 类型映射
# --------------------------------------------------------------------------- #
_RIS_TYPE_MAP = {
    "jour": ("ARTICLE", "JOURNAL"),
    "jfull": ("ARTICLE", "JOURNAL"),
    "ejour": ("ARTICLE", "JOURNAL"),
    "mgzn": ("ARTICLE", "JOURNAL"),
    "thes": ("ARTICLE", "THESIS"),
    "diss": ("ARTICLE", "THESIS"),
    "book": ("BOOK", "BOOK"),
    "eboo": ("BOOK", "BOOK"),
    "chap": ("CHAPTER", "CHAPTER"),
    "echap": ("CHAPTER", "CHAPTER"),
    "conf": ("ARTICLE", "CONFERENCE"),
    "cpaper": ("ARTICLE", "CONFERENCE"),
    "news": ("ARTICLE", "NEWSPAPER"),
    "rprt": ("ARTICLE", "REPORT"),
    "std": ("ARTICLE", "STANDARD"),
    "pat": ("ARTICLE", "PATENT"),
    "unpb": ("ARTICLE", "PREPRINT"),
}


def _classify_type(text) -> tuple:
    """平台类型串 → ``(kind, doc_type)``。

    ``kind`` 只能取 ``works.kind`` CHECK 约束里的三档，所以中文硕博论文
    （``Dissertation/Thesis``）落在 ``ARTICLE`` + ``doc_type="THESIS"``。
    """
    raw = str(text or "").strip()
    key = raw.casefold().strip()
    if key in _RIS_TYPE_MAP:
        return _RIS_TYPE_MAP[key]
    if not key:
        return ("ARTICLE", "")
    for word in ("thesis", "dissertation", "学位论文", "硕博士论文"):
        if word in key:
            return ("ARTICLE", "THESIS")
    if "chapter" in key or "章节" in key:
        return ("CHAPTER", "CHAPTER")
    if "book" in key or "专著" in key or "图书" in key:
        return ("BOOK", "BOOK")
    if "conference" in key or "proceeding" in key or "会议" in key:
        return ("ARTICLE", "CONFERENCE")
    if "newspaper" in key or "报纸" in key:
        return ("ARTICLE", "NEWSPAPER")
    if "report" in key or "报告" in key:
        return ("ARTICLE", "REPORT")
    if "standard" in key or "标准" in key:
        return ("ARTICLE", "STANDARD")
    if "patent" in key or "专利" in key:
        return ("ARTICLE", "PATENT")
    if "journal" in key or "article" in key or "期刊" in key:
        return ("ARTICLE", "JOURNAL")
    return ("ARTICLE", "")


_GB_CODE_KIND = {
    "J": ("ARTICLE", "JOURNAL"),
    "D": ("ARTICLE", "THESIS"),
    "M": ("BOOK", "BOOK"),
    "C": ("ARTICLE", "CONFERENCE"),
    "G": ("ARTICLE", ""),
    "N": ("ARTICLE", "NEWSPAPER"),
    "R": ("ARTICLE", "REPORT"),
    "S": ("ARTICLE", "STANDARD"),
    "P": ("ARTICLE", "PATENT"),
    "A": ("ARTICLE", ""),
    "Z": ("ARTICLE", ""),
    "EB": ("ARTICLE", ""),
    "DB": ("ARTICLE", ""),
    "CP": ("ARTICLE", "CONFERENCE"),
    "DZ": ("ARTICLE", ""),
}


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _pick_values(fields, *tags) -> list:
    """按**调用方给的优先级**取字段值：``tags`` 里排在前面的标签先出现。

    这一点很重要——知网的 RefWorks 里 ``PB``（授予单位）与 ``AD``（院系）同时
    存在，若按文档顺序取值，会把"北京师范大学文学院"当成学位授予单位。
    """
    out = []
    for tag in tags:
        wanted = str(tag).upper()
        for name, value in fields:
            if str(name).upper() == wanted and value:
                out.append(value)
    return out


def _pick_first(fields, *tags) -> str:
    found = _pick_values(fields, *tags)
    return found[0] if found else ""


def _tidy(value) -> str:
    return str(value or "").strip().strip("\u3000").strip()


def _strip_trailing(text: str) -> str:
    """去掉句末标点。中英文混排的题录里 ".", "。", "．" 都会出现。"""
    return re.sub(r"[\s.．。;,，、]+$", "", str(text or "")).strip()


_YEAR_RE = re.compile(r"(?:1[6-9]|20)\d{2}")
_DOI_RE = re.compile(r"10\.\d{4,9}/[^\s<>\"',，；;）)】]+", re.I)
_PAGES_RE = re.compile(r"^[0-9]{1,6}(?:\s*[-–—~]\s*[0-9]{1,6})?$")


def _year_of(text) -> int | None:
    match = _YEAR_RE.search(str(text or ""))
    return int(match.group(0)) if match else None


def _doi_of(text) -> str:
    match = _DOI_RE.search(str(text or ""))
    if not match:
        return ""
    return normalize_doi(_strip_trailing(match.group(0))) or ""


def _pages_of(text) -> str:
    body = _strip_trailing(str(text or "")).replace("–", "-").replace("—", "-")
    return body if _PAGES_RE.match(body) else ""


def _clean_authors(values) -> tuple:
    """作者串列表 → 去标记、去空的作者元组（保持原顺序，不猜补）。"""
    out = []
    for value in values or ():
        for part in re.split(r"[;；,，、]", str(value or "")):
            name = re.sub(r"^\s*\[?\d+\]?\s*", "", part).strip()
            name = name.strip("*†‡§¶").strip(".．,，;；")
            if name and name not in out:
                out.append(name)
    return tuple(out)


def _first_author(authors) -> str | None:
    """第一作者：中文存全名，英文沿用 DOFE 的"取姓"规则。"""
    for name in authors or ():
        text = str(name or "").strip()
        if not text:
            continue
        if has_cjk(text):
            return text
        return extract_first_author_family(text)
    return None


def _language_of(*parts) -> str:
    if any(has_cjk(part) for part in parts):
        return "zh"
    if any(str(part or "").strip() for part in parts):
        return "en"
    return ""


_DEGREE_RE = re.compile(r"(博士|硕士)(?:学位)?(?:论文|研究|研究生)?")


def _degree_of(text) -> str:
    """学位级别：题名/摘要里常写"…硕士学位论文"，比任何字段都直接。"""
    match = _DEGREE_RE.search(str(text or ""))
    return match.group(1) if match else ""


# --------------------------------------------------------------------------- #
# 平台标识（URL → cnki / wanfang / cqvip / ncpssd / pubscholar）
# --------------------------------------------------------------------------- #
_PLATFORM_HOSTS = (
    ("cnki.net", "cnki"),
    ("cnki.com.cn", "cnki"),
    ("wanfangdata.com.cn", "wanfang"),
    ("cqvip.com", "cqvip"),
    ("ncpssd.org", "ncpssd"),
    ("ncpssd.cn", "ncpssd"),
    ("pubscholar.cn", "pubscholar"),
)


def platform_ids_from_url(url) -> dict:
    """详情页链接 → ``{平台: 标识}``。认不出就返回空字典（绝不编一个 ID）。

    知网两种链接形状都要认：老式 ``detail.aspx?dbcode=CJFD&filename=XXX``（ID
    原样可用），以及只带一个会话令牌 ``kcms2/article/abstract?v=…`` 的那种——
    后者取不到稳定标识，宁可只留链接。
    """
    text = str(url or "").strip()
    if not text:
        return {}
    if "://" not in text:
        text = "https://" + text
    try:
        parsed = urlparse(text)
    except ValueError:
        return {}
    host = (parsed.netloc or "").casefold()
    platform = ""
    for needle, name in _PLATFORM_HOSTS:
        if needle in host:
            platform = name
            break
    if not platform:
        return {}
    query = {key.casefold(): values for key, values in
             parse_qs(parsed.query or "").items() if values}
    segments = [part for part in (parsed.path or "").split("/") if part]

    def first(*keys) -> str:
        for key in keys:
            values = query.get(key)
            if values and str(values[0]).strip():
                return str(values[0]).strip()
        return ""

    identifier = ""
    if platform == "cnki":
        filename = first("filename")
        dbname = first("dbname", "dbcode")
        if filename:
            identifier = "%s:%s" % (dbname, filename) if dbname else filename
    elif platform == "wanfang":
        identifier = first("id")
        if not identifier:
            for part in reversed(segments):
                if part and "." not in part:
                    identifier = part
                    break
    elif platform == "cqvip":
        identifier = first("id")
        if not identifier:
            for part in reversed(segments):
                if part.isdigit():
                    identifier = part
                    break
    else:
        identifier = first("id", "docid", "articleid")
        if not identifier and segments:
            tail = segments[-1]
            if "." not in tail:
                identifier = tail
    return {platform: identifier} if identifier else {}


def _ids_from_urls(urls) -> tuple:
    merged: dict = {}
    for url in urls or ():
        for key, value in platform_ids_from_url(url).items():
            if key not in merged:
                merged[key] = value
    return tuple(merged.items())


# --------------------------------------------------------------------------- #
# 统一的记录构造
# --------------------------------------------------------------------------- #
def _build_record(*, title, authors, year, journal="", volume="", issue="", pages="",
                  doi="", url="", institution="", kind="ARTICLE", doc_type="",
                  degree="", abstract="", raw="", external_ids=(), status="review",
                  decided_by="", tier="C", source="", language=None) -> BibRecord | None:
    """所有格式的公共出口。题名与作者都空时返回 ``None``——那是"什么也没抽到"。"""
    clean_title = _strip_trailing(_tidy(title))
    clean_authors = _clean_authors(authors)
    if not clean_title and not clean_authors:
        return None
    ids = list(normalize_external_ids(external_ids))
    for key, value in _ids_from_urls([url]):
        if all(existing != key for existing, _ in ids):
            ids.append((key, value))
    return BibRecord(
        doi=_doi_of(doi) or _doi_of(raw) or None,
        title=clean_title,
        first_author_family=_first_author(clean_authors),
        authors=clean_authors,
        year=year if isinstance(year, int) else _year_of(str(year or "")),
        kind=kind,
        journal=_strip_trailing(_tidy(journal)),
        volume=_tidy(volume),
        issue=_tidy(issue),
        pages=_pages_of(pages),
        confirmation_status=status,
        decided_by=decided_by,
        source=source,
        tier=tier,
        raw_citation=_tidy(raw),
        external_ids=tuple(ids),
        source_url=_tidy(url),
        doc_type=doc_type,
        degree=_tidy(degree) or (_degree_of(clean_title) if doc_type == "THESIS" else ""),
        institution=_strip_trailing(_tidy(institution)),
        language=language if language is not None else _language_of(clean_title, *clean_authors),
    )


# --------------------------------------------------------------------------- #
# 1) CNKI RefWorks 导出
# --------------------------------------------------------------------------- #
#: 标签必须顶格。缩进行是上一个字段的续行（长摘要会被写字板折成好几行）。
_REFWORKS_LINE_RE = re.compile(r"^(?P<tag>[A-Z][A-Z0-9])\s+(?P<value>.*)$")


def _blocks_refworks(text: str) -> list:
    blocks, current = [], []
    for line in text.splitlines():
        raw = line.rstrip()
        if raw.strip().upper() == "ER":
            if current:
                blocks.append(current)
            current = []
            continue
        if not raw.strip():
            continue
        current.append(raw)
    if current:
        blocks.append(current)
    return blocks


def _fields_refworks(block) -> list:
    """``[(标签, 值), …]``，续行并回上一条。同一个标签可能出现多次（``A1``）。"""
    fields: list = []
    for raw in block:
        match = _REFWORKS_LINE_RE.match(raw)
        if match:
            fields.append((match.group("tag").upper(), match.group("value").strip()))
        elif fields:
            tag, value = fields[-1]
            fields[-1] = (tag, (value + " " + raw.strip()).strip())
    return fields


def _parse_refworks(text: str, source: str) -> list:
    out = []
    for block in _blocks_refworks(text):
        fields = _fields_refworks(block)
        raw = "\n".join(block)

        values = lambda *tags: _pick_values(fields, *tags)  # noqa: E731
        first_value = lambda *tags: _pick_first(fields, *tags)  # noqa: E731

        kind, doc_type = _classify_type(first_value("RT", "ST"))
        authors = tuple(values("A1", "A2", "AU"))
        pages = first_value("OP", "SP")
        end_page = first_value("EP")
        if pages and end_page and end_page not in pages:
            pages = "%s-%s" % (pages, end_page)
        link = first_value("LK", "UL", "UR")
        ids = _ids_from_urls([link])
        record = _build_record(
            title=first_value("T1", "TI"),
            authors=authors,
            year=_year_of(first_value("YR", "FD")),
            journal=first_value("JF", "JO", "T2"),
            volume=first_value("VO"),
            issue=first_value("IS"),
            pages=pages,
            doi=first_value("DO"),
            url=link,
            institution=first_value("PB", "AD"),
            kind=kind,
            doc_type=doc_type,
            abstract=first_value("AB", "N2"),
            raw=raw,
            external_ids=ids,
            status="confirmed",
            decided_by="auto",
            tier="A",
            source=source or "refworks",
        )
        if record is not None:
            out.append(_finalize_export(record))
    return out


def _finalize_export(record: BibRecord) -> BibRecord:
    """结构化题录的收尾：带 DOI 就是 ``DIRECT``，否则稳定的 A 档。

    "结构完整才确认"这一步由调用方（:func:`_build_record` 的入参）保证：缺题名
    或缺作者的块会在这里被降回 ``review``——**绝不**用平台格式的权威性去补一条
    其实没解析出来的字段。
    """
    complete = bool(record.title and (record.first_author_family or record.authors))
    if record.doi:
        return _replace(record, confirmation_status="confirmed", decided_by="direct_doi",
                        tier="DIRECT")
    if complete and (record.year or record.external_ids):
        return _replace(record, confirmation_status="confirmed", decided_by="auto", tier="A")
    return _replace(record, confirmation_status="review", decided_by="", tier="C")


def _replace(record: BibRecord, **changes) -> BibRecord:
    from dataclasses import replace

    return replace(record, **changes)


# --------------------------------------------------------------------------- #
# 2) RIS（知网 / 万方 / 维普 / 通用）
# --------------------------------------------------------------------------- #
_RIS_LINE_RE = re.compile(r"^(?P<tag>[A-Z][A-Z0-9])\s{1,4}-\s?(?P<value>.*)$")


def _ris_blocks(text: str) -> list:
    blocks, current = [], []
    for line in text.splitlines():
        match = _RIS_LINE_RE.match(line.rstrip())
        tag = match.group("tag").upper() if match else ""
        if tag == "TY":
            if current:
                blocks.append(current)
            current = [(tag, match.group("value").strip())]
            continue
        if not current:
            continue
        if tag == "ER":
            blocks.append(current)
            current = []
            continue
        if match:
            current.append((tag, match.group("value").strip()))
        elif current:
            last_tag, last_value = current[-1]
            current[-1] = (last_tag, (last_value + " " + line.strip()).strip())
    if current:
        blocks.append(current)
    return blocks


def _parse_ris(text: str, source: str) -> list:
    out = []
    for block in _ris_blocks(text):
        values = lambda *tags: _pick_values(block, *tags)  # noqa: E731
        first_value = lambda *tags: _pick_first(block, *tags)  # noqa: E731

        kind, doc_type = _classify_type(first_value("TY"))
        pages = first_value("SP")
        end_page = first_value("EP")
        if pages and end_page and end_page not in pages:
            pages = "%s-%s" % (pages, end_page)
        link = first_value("UR", "L1", "L2")
        record = _build_record(
            title=first_value("TI", "T1", "CT"),
            authors=tuple(values("AU", "A1", "A2")),
            year=_year_of(first_value("PY", "Y1", "DA")),
            journal=first_value("JO", "JF", "T2", "JA"),
            volume=first_value("VL", "V1"),
            issue=first_value("IS", "V2"),
            pages=pages,
            doi=first_value("DO"),
            url=link,
            institution=first_value("PB", "I1"),
            kind=kind,
            doc_type=doc_type,
            abstract=first_value("AB", "N2"),
            raw="\n".join("%s  - %s" % pair for pair in block),
            external_ids=_ids_from_urls([link]),
            status="confirmed",
            decided_by="auto",
            tier="A",
            source=source or "ris",
        )
        if record is not None:
            out.append(_finalize_export(record))
    return out


# --------------------------------------------------------------------------- #
# 3) EndNote Tagged（.enw）
# --------------------------------------------------------------------------- #
_ENW_LINE_RE = re.compile(r"^(?P<tag>%[0-9A-Za-z@!#$&()*+<>^~])\s*(?P<value>.*)$")


def _enw_blocks(text: str) -> list:
    blocks, current = [], []
    for line in text.splitlines():
        match = _ENW_LINE_RE.match(line.rstrip())
        if match:
            current.append((match.group("tag"), match.group("value").strip()))
            continue
        if not line.strip():
            if current:
                blocks.append(current)
                current = []
            continue
        if current:
            tag, value = current[-1]
            current[-1] = (tag, (value + " " + line.strip()).strip())
    if current:
        blocks.append(current)
    return blocks


def _parse_endnote(text: str, source: str) -> list:
    out = []
    for block in _enw_blocks(text):
        values = lambda *tags: _pick_values(block, *tags)  # noqa: E731
        first_value = lambda *tags: _pick_first(block, *tags)  # noqa: E731

        kind, doc_type = _classify_type(first_value("%0"))
        if doc_type == "" and has_cjk(first_value("%9")):
            kind, doc_type = _classify_type(first_value("%9"))
        link = first_value("%U")
        degree_text = first_value("%9", "%?")
        record = _build_record(
            title=first_value("%T"),
            authors=tuple(values("%A")),
            year=_year_of(first_value("%D", "%8")),
            journal=first_value("%J", "%B"),
            volume=first_value("%V"),
            issue=first_value("%N"),
            pages=first_value("%P"),
            doi=first_value("%R"),
            url=link,
            institution=first_value("%I", "%C"),
            kind=kind,
            doc_type=doc_type,
            degree=_degree_of(degree_text),
            abstract=first_value("%X"),
            raw="\n".join("%s %s" % pair for pair in block),
            external_ids=_ids_from_urls([link]),
            status="confirmed",
            decided_by="auto",
            tier="A",
            source=source or "endnote",
        )
        if record is not None:
            out.append(_finalize_export(record))
    return out


# --------------------------------------------------------------------------- #
# 4) NoteExpress
# --------------------------------------------------------------------------- #
_NE_LINE_RE = re.compile(r"^\s*\{(?P<tag>[^}]+)\}\s*:\s*(?P<value>.*)$")

_NE_FIELD_ALIASES = {
    "title": "title",
    "author": "author",
    "authors": "author",
    "journal": "journal",
    "secondary title": "journal",
    "year": "year",
    "date": "year",
    "volume": "volume",
    "issue": "issue",
    "number": "issue",
    "pages": "pages",
    "doi": "doi",
    "url": "url",
    "link to full-text": "url",
    "publisher": "institution",
    "institution": "institution",
    "university": "institution",
    "abstract": "abstract",
    "keywords": "keywords",
    "reference type": "type",
}


def _ne_blocks(text: str) -> list:
    blocks, current = [], []
    for line in text.splitlines():
        match = _NE_LINE_RE.match(line.rstrip())
        if not match:
            if not line.strip() and current:
                blocks.append(current)
                current = []
            continue
        tag = match.group("tag").strip().casefold()
        if tag == "reference type" and current:
            blocks.append(current)
            current = []
        current.append((tag, match.group("value").strip()))
    if current:
        blocks.append(current)
    return blocks


def _parse_noterexpress(text: str, source: str) -> list:
    out = []
    for block in _ne_blocks(text):
        merged: dict = {}
        for tag, value in block:
            field = _NE_FIELD_ALIASES.get(tag, tag)
            if not value:
                continue
            if field == "author":
                merged["author"] = (merged.get("author", "") + ";" + value).strip(";")
            elif field not in merged:
                merged[field] = value
        kind, doc_type = _classify_type(merged.get("type"))
        link = merged.get("url", "")
        record = _build_record(
            title=merged.get("title", ""),
            authors=(merged.get("author", ""),),
            year=_year_of(merged.get("year")),
            journal=merged.get("journal", ""),
            volume=merged.get("volume", ""),
            issue=merged.get("issue", ""),
            pages=merged.get("pages", ""),
            doi=merged.get("doi", ""),
            url=link,
            institution=merged.get("institution", ""),
            kind=kind,
            doc_type=doc_type,
            abstract=merged.get("abstract", ""),
            raw="\n".join("{%s}: %s" % pair for pair in block),
            external_ids=_ids_from_urls([link]),
            status="confirmed",
            decided_by="auto",
            tier="A",
            source=source or "noterexpress",
        )
        if record is not None:
            out.append(_finalize_export(record))
    return out


# --------------------------------------------------------------------------- #
# 5) GB/T 7714 中文引文
# --------------------------------------------------------------------------- #
_LEADING_INDEX_RE = re.compile(
    r"^\s*(?:[\[［]\s*\d+\s*[\]］]|[(（]\s*\d+\s*[)）]|\d+\s*[.、．)）])\s*")
_GB_TYPE_RE = re.compile(r"[\[［]\s*(?P<code>[A-Z]{1,3})\s*(?:/\s*OL\s*)?[\]］]")

_GB_JOURNAL_TAIL_RE = re.compile(
    r"^(?P<venue>[^,，.．]+?)\s*[,，]\s*(?P<year>(?:1[6-9]|20)\d{2})"
    r"(?:\s*[,，]\s*(?P<volume>[0-9]+)?\s*(?:[(（]\s*(?P<issue>[^)）]*?)\s*[)）])?)?"
    r"(?:\s*[:：]\s*(?P<pages>[0-9]+(?:\s*[-–—~]\s*[0-9]+)?))?")
_GB_INSTITUTION_TAIL_RE = re.compile(
    r"^(?:(?P<place>[^:：,，.．]+?)\s*[:：]\s*)?"
    r"(?P<institution>[^,，.．:：]+?)\s*[,，]\s*(?P<year>(?:1[6-9]|20)\d{2})"
    r"(?:\s*[:：]\s*(?P<pages>[0-9]+(?:\s*[-–—~]\s*[0-9]+)?))?")
_GB_NEWSPAPER_TAIL_RE = re.compile(
    r"^(?P<venue>[^,，.．]+?)\s*[,，]\s*(?P<date>(?:1[6-9]|20)\d{2}[-–—/.]\d{1,2}[-–—/.]\d{1,2})"
    r"(?:[(（]\s*(?P<issue>[^)）]*?)\s*[)）])?")


def _split_authors_title(head: str) -> tuple:
    """``"张三, 李四. 人工智能赋能教育评价研究"`` → 作者串 + 题名。

    作者与题名之间只有一个句点，所以取**最后一个**"后面还剩至少 4 个字符"的句点
    作为分界：题名内部偶然出现的句点（``"……Vol. 2"``）不会被误当成边界。
    """
    text = _strip_trailing(head)
    best = None
    for match in re.finditer(r"[.．]\s*", text):
        if len(text[match.end():].strip()) >= 4:
            best = match
    if best is None:
        return "", text
    return text[:best.start()].strip(), text[best.end():].strip()


def parse_gb7714_entry(text, *, source: str = "gb7714", number=None) -> BibRecord | None:
    """一条 GB/T 7714 引文 → ``BibRecord``；认不出类型标识就返回 ``None``。

    支持 ``[J]`` / ``[J/OL]`` / ``[D]`` / ``[D/OL]`` / ``[M]`` / ``[C]`` / ``[N]``
    / ``[R]`` / ``[S]`` / ``[P]`` / ``[EB/OL]``，序号可以是 ``[1]`` / ``（1）`` /
    ``1.`` / 没有序号，标点全角半角混用也能解析。

    **没有权威源复核之前一律 ``review``**：写法再标准也只是"人打的"，
    ``tier`` 只按结构完整度给 B/C。带 DOI 的条目仍进 ``review``，让下游按 DOI 去
    正常核查——那才是把 B 档变成 A 档的正路。
    """
    raw = _tidy(text)
    if not raw:
        return None
    body = _strip_trailing(_LEADING_INDEX_RE.sub("", raw).strip())
    match = _GB_TYPE_RE.search(body)
    if not match:
        return None
    code = match.group("code").upper()
    if code not in _GB_CODE_KIND:
        return None
    kind, doc_type = _GB_CODE_KIND[code]
    head = body[:match.start()]
    tail = _strip_trailing(body[match.end():].lstrip(".． \u3000"))

    authors_text, title = _split_authors_title(head)
    authors = _clean_authors((authors_text,))

    journal = volume = issue = pages = institution = degree = ""
    year = None
    if code == "N":
        found = _GB_NEWSPAPER_TAIL_RE.match(tail)
        if found:
            journal = found.group("venue")
            year = _year_of(found.group("date"))
            issue = found.group("issue") or ""
    elif doc_type == "THESIS":
        found = _GB_INSTITUTION_TAIL_RE.match(tail)
        if found:
            institution = found.group("institution")
            year = _year_of(found.group("year"))
            pages = found.group("pages") or ""
            degree = _degree_of(title) or _degree_of(raw)
    elif kind == "BOOK":
        found = _GB_INSTITUTION_TAIL_RE.match(tail)
        if found:
            institution = found.group("institution")
            year = _year_of(found.group("year"))
            pages = found.group("pages") or ""
    else:
        found = _GB_JOURNAL_TAIL_RE.match(tail)
        if found:
            journal = found.group("venue")
            year = _year_of(found.group("year"))
            volume = found.group("volume") or ""
            issue = found.group("issue") or ""
            pages = found.group("pages") or ""
        else:
            # 只有年份也要救：`[J]. 2024.` 这种残缺写法至少能进 review。
            year = _year_of(tail)

    if year is None:
        year = _year_of(tail)

    complete = bool(title and authors and year and (journal or institution))
    record = _build_record(
        title=title,
        authors=authors,
        year=year,
        journal=journal,
        volume=volume,
        issue=issue,
        pages=pages,
        doi=_doi_of(tail) or _doi_of(raw),
        url=_first_url(tail),
        institution=institution,
        kind=kind,
        doc_type=doc_type,
        degree=degree,
        raw=raw,
        status="review",
        decided_by="",
        tier="B" if complete else "C",
        source=source,
    )
    return record


def _first_url(text) -> str:
    match = re.search(r"https?://[^\s<>\"'，；;）)】]+", str(text or ""))
    return match.group(0) if match else ""


def parse_gb7714_text(text, *, source: str = "gb7714") -> list:
    """一段（每行一条）中文引文 → ``BibRecord`` 列表；解析不了的行静默跳过。

    续行按"上一行没有以句末标点收尾"合并：从 PDF 复制出来的引文常被折成两行，
    逐行解析会把题名截断。
    """
    records = []
    buffer = ""
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if buffer and not re.search(r"[.．。]$", buffer):
            buffer = (buffer + " " + line).strip()
        else:
            if buffer:
                record = parse_gb7714_entry(buffer, source=source)
                if record is not None:
                    records.append(record)
            buffer = line
    if buffer:
        record = parse_gb7714_entry(buffer, source=source)
        if record is not None:
            records.append(record)
    return records


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def parse_bib_export_text(text, *, source: str = "") -> list:
    """已知是题录导出的文本 → ``BibRecord`` 列表（按格式自动分派）。"""
    fmt = detect_bib_format(text)
    if fmt == "noterexpress":
        return _parse_noterexpress(text, source)
    if fmt == "ris":
        return _parse_ris(text, source)
    if fmt == "endnote":
        return _parse_endnote(text, source)
    if fmt == "refworks":
        return _parse_refworks(text, source)
    return []


def read_text_file(path) -> str:
    """与 ``orchestrator.read_text`` 同一套编码回退顺序（UTF-8 → UTF-16 → GB18030）。

    中文题录导出在国内工具里经常是 GB18030 / UTF-16，直接 ``utf-8`` 读会抛
    ``UnicodeDecodeError``，而用户看到的只是一句"解析失败"。
    """
    target = Path(path)
    for encoding in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            return target.read_text(encoding=encoding)
        except UnicodeError:
            continue
    return target.read_text(encoding="utf-8", errors="replace")


def parse_bib_export(path, *, source: str = "") -> list:
    """读一个文件并按题录格式解析。识别不出格式时返回空列表（不猜）。"""
    return parse_bib_export_text(read_text_file(path), source=source or Path(path).name)


def split_bilingual_citations(text) -> tuple:
    """中英混合引文 → ``([("cn", BibRecord) | ("en", 文本块), …], 警告列表)``。

    中文行逐行交给 :func:`parse_gb7714_entry`，连续的非中文行拼成一个块交回
    DOFE（英文链路一字未改）。保持原序是硬要求：用户看到的次序必须和他粘贴的
    次序一致，否则"第 3 条被跳过了"会变成一个查不下去的谜。

    解析不出来的中文行**不伪装成英文**（那会让 DOFE 拿一嘴中文去查 Crossref，
    换来一堆与题无关的候选），而是明确记一条警告后跳过。
    """
    plan: list = []
    warnings: list = []
    english: list = []

    def flush() -> None:
        if english:
            plan.append(("en", "\n".join(english)))
            english.clear()

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if not is_chinese_citation(line):
            english.append(line)
            continue
        flush()
        record = parse_gb7714_entry(line)
        if record is None:
            warnings.append("第 %d 行中文引文没有 GB/T 7714 文献类型标识，已跳过：%s"
                            % (len(plan) + 1, line[:60]))
            continue
        plan.append(("cn", record))
    flush()
    return plan, warnings
