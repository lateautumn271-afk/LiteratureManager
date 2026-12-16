"""多源检索的解析内核（Wave 53 自 search_sources 拆出的内部辅助模块）。

只做纯数据清洗与解析：URL 构建、OpenAlex / Semantic Scholar / Crossref / Europe PMC
响应 → 统一的 hit 字典。不发起任何网络请求，不写盘、不读环境变量。
"""
from __future__ import annotations

import re
from html import unescape

from .bib_record import normalize_doi

S2_FIELDS = ("title,abstract,year,venue,citationCount,influentialCitationCount,tldr,"
             "externalIds,publicationTypes,authors,publicationDate")
OPENALEX_SELECT = ("id,doi,title,display_name,authorships,publication_year,primary_location,"
                   "type,language,cited_by_count,fwci,is_retracted,abstract_inverted_index,"
                   "summary_stats,biblio")
_MARKUP_RE = re.compile(r"</?[a-zA-Z][^>]*>")


def clean(value) -> str:
    return " ".join(unescape(str(value or "")).replace("\n", " ").split()).strip()


def strip_markup(value) -> str:
    return clean(_MARKUP_RE.sub(" ", str(value or "")))


def to_int(value) -> int | None:
    try:
        return int(float(str(value).strip())) if not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def to_float(value) -> float | None:
    try:
        return float(str(value).strip()) if not isinstance(value, bool) else None
    except (TypeError, ValueError):
        return None


def normalize_type(value) -> str:
    raw = str(value or "").strip().casefold()
    if not raw:
        return ""
    if "retract" in raw or "withdraw" in raw:
        return "retraction"
    if "dissertation" in raw or "thesis" in raw:
        return "dissertation"
    if "erratum" in raw or "corrigendum" in raw:
        return "erratum"
    for token in ("paratext", "editorial", "letter", "dataset", "preface", "book-review"):
        if token in raw:
            return token
    if "review" in raw:
        return "review"
    if "preprint" in raw or "posted-content" in raw:
        return "preprint"
    if "chapter" in raw or "section" in raw:
        return "chapter"
    if "book" in raw or "monograph" in raw:
        return "book"
    if "article" in raw or "journal" in raw or "proceedings" in raw or "conference" in raw:
        return "article"
    return raw


def parse_abstract_inverted_index(index) -> str:
    """OpenAlex ``abstract_inverted_index``（词→位置表）→ 简洁摘要。"""
    if not isinstance(index, dict) or not index:
        return ""
    slots = [(pos, str(word)) for word, positions in index.items()
             for pos in (positions or ()) if isinstance(pos, int) and not isinstance(pos, bool)]
    if not slots:
        return ""
    slots.sort(key=lambda item: item[0])
    return clean(" ".join(word for _pos, word in slots))


def make_hit(source: str, **fields) -> dict:
    hit = {"source": source, "doi": None, "title": "", "authors": [], "year": None,
           "journal": "", "type": "", "language": "", "abstract": "", "cited_by_count": 0,
           "venue_if": None, "h_index": None, "fwci": None, "influential_citations": 0,
           "is_retracted": False, "external_ids": {}, "source_url": "", "volume": "",
           "issue": "", "pages": "", "doc_type": "", "institution": "", "degree": ""}
    hit.update(fields)
    hit["doi"] = normalize_doi(hit.get("doi"))
    for key in ("title", "journal", "abstract"):
        hit[key] = strip_markup(hit.get(key))
    hit["authors"] = [str(a).strip() for a in (hit.get("authors") or []) if str(a).strip()]
    hit["year"], hit["type"] = to_int(hit.get("year")), normalize_type(hit.get("type"))
    hit["cited_by_count"] = to_int(hit.get("cited_by_count")) or 0
    hit["influential_citations"] = to_int(hit.get("influential_citations")) or 0
    hit["venue_if"], hit["h_index"] = to_float(hit.get("venue_if")), to_int(hit.get("h_index"))
    hit["fwci"] = to_float(hit.get("fwci"))
    hit["is_retracted"] = bool(hit.get("is_retracted"))
    hit["language"] = str(hit.get("language") or "").strip().lower()
    if not isinstance(hit.get("external_ids"), dict):
        hit["external_ids"] = {}
    return hit


# --------------------------------------------------------------------------- #
# OpenAlex
# --------------------------------------------------------------------------- #
def openalex_types(work_types) -> str:
    key = str(work_types or "research_review").strip().casefold()
    if key in ("", "all", "*"):
        return ""
    if key in ("research_review", "research"):
        return "article|review"
    return "|".join(dict.fromkeys(t.strip() for t in key.replace(";", ",").split(",") if t.strip()))


def parse_openalex_work(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    loc = item.get("primary_location") if isinstance(item.get("primary_location"), dict) else {}
    src = loc.get("source") if isinstance(loc.get("source"), dict) else {}
    authors = [str((a.get("author") or {}).get("display_name")) for a in (item.get("authorships") or [])
               if isinstance(a, dict) and isinstance(a.get("author"), dict)
               and (a.get("author") or {}).get("display_name")]
    stats = item.get("summary_stats") if isinstance(item.get("summary_stats"), dict) else {}
    src_stats = src.get("summary_stats") if isinstance(src.get("summary_stats"), dict) else {}
    venue_if = to_float(stats.get("2yr_mean_citedness"))
    if venue_if is None:
        venue_if = to_float(src_stats.get("2yr_mean_citedness"))
    h_index = to_int(stats.get("h_index"))
    if h_index is None:
        h_index = to_int(src_stats.get("h_index"))
    biblio = item.get("biblio") if isinstance(item.get("biblio"), dict) else {}
    first, last = biblio.get("first_page"), biblio.get("last_page")
    pages = "%s-%s" % (first, last) if (first and last and str(first) != str(last)) else str(first or "")
    hit = make_hit("openalex", doi=item.get("doi"), title=item.get("title") or item.get("display_name"),
                   authors=authors, year=item.get("publication_year"), journal=src.get("display_name"),
                   type=item.get("type"), language=item.get("language"),
                   abstract=parse_abstract_inverted_index(item.get("abstract_inverted_index")),
                   cited_by_count=item.get("cited_by_count"), fwci=item.get("fwci"),
                   venue_if=venue_if, h_index=h_index, is_retracted=bool(item.get("is_retracted")),
                   volume=biblio.get("volume"), issue=biblio.get("issue"), pages=pages)
    hit["_oa_sid"] = str(src.get("id") or "").rsplit("/", 1)[-1]
    if hit["doi"] and not hit["source_url"]:
        hit["source_url"] = "https://doi.org/" + hit["doi"]
    return hit


# --------------------------------------------------------------------------- #
# Semantic Scholar
# --------------------------------------------------------------------------- #
def parse_s2_paper(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    ext = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
    tldr = item.get("tldr") if isinstance(item.get("tldr"), dict) else {}
    types = item.get("publicationTypes") or []
    joined = " ".join(str(t) for t in types).casefold() if isinstance(types, (list, tuple)) else str(types).casefold()
    ptype = "review" if "review" in joined else ("article" if any(
        k in joined for k in ("journal", "conference", "article")) else ("book" if "book" in joined else ""))
    authors = [str(a.get("name")).strip() for a in (item.get("authors") or [])
               if isinstance(a, dict) and str(a.get("name") or "").strip()]
    hit = make_hit("semantic_scholar", doi=ext.get("DOI") or item.get("doi"), title=item.get("title"),
                   authors=authors, year=item.get("year"), journal=item.get("venue"), type=ptype,
                   abstract=item.get("abstract") or tldr.get("text"), cited_by_count=item.get("citationCount"),
                   influential_citations=item.get("influentialCitationCount"))
    if hit["doi"] and not hit["source_url"]:
        hit["source_url"] = "https://doi.org/" + hit["doi"]
    return hit


# --------------------------------------------------------------------------- #
# Crossref
# --------------------------------------------------------------------------- #
def crossref_year(item: dict) -> int | None:
    for key in ("published", "issued", "published-print", "published-online", "created"):
        part = item.get(key)
        parts = part.get("date-parts") if isinstance(part, dict) else []
        if parts and parts[0] and isinstance(parts[0][0], int):
            return parts[0][0]
    return None


def crossref_retracted(item: dict) -> bool:
    if str(item.get("type") or "").casefold() in ("retraction", "withdrawal"):
        return True
    for entry in item.get("update-to") or []:
        if isinstance(entry, dict) and any(t in str(entry.get("type") or "").casefold()
                                            for t in ("retract", "withdraw")):
            return True
    relation = item.get("relation") if isinstance(item.get("relation"), dict) else {}
    return any("retract" in str(key).casefold() for key in relation)


def crossref_names(raw) -> list:
    out = []
    for entry in raw or []:
        if isinstance(entry, str) and entry.strip():
            out.append(entry.strip())
        elif isinstance(entry, dict):
            family, given = str(entry.get("family") or "").strip(), str(entry.get("given") or "").strip()
            name = ("%s %s" % (given, family)).strip() if family else str(entry.get("name") or entry.get("literal") or "").strip()
            if name:
                out.append(name)
    return out


def parse_crossref_item(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    titles, container = item.get("title") or [], item.get("container-title") or []
    title = titles[0] if isinstance(titles, (list, tuple)) and titles else item.get("title")
    journal = container[0] if isinstance(container, (list, tuple)) and container else container
    hit = make_hit("crossref", doi=item.get("DOI"), title=title, authors=crossref_names(item.get("author")),
                   year=crossref_year(item), journal=journal, type=item.get("type"),
                   language=item.get("language"), abstract=item.get("abstract"),
                   cited_by_count=item.get("is-referenced-by-count"),
                   is_retracted=crossref_retracted(item), volume=item.get("volume"),
                   issue=item.get("issue"), pages=item.get("page"), source_url=item.get("URL") or "")
    if hit["doi"] and not hit["source_url"]:
        hit["source_url"] = "https://doi.org/" + hit["doi"]
    return hit


# --------------------------------------------------------------------------- #
# Europe PMC
# --------------------------------------------------------------------------- #
def lucene_safe(text) -> str:
    return str(text or "").replace('"', " ").replace("\\", " ").strip()


def epmc_query(params) -> str:
    clauses = ["(%s)" % params.query.strip()] if params.query else []
    if params.author:
        clauses.append('AUTH:"%s"' % lucene_safe(params.author))
    if params.journal:
        clauses.append('JOURNAL:"%s"' % lucene_safe(params.journal))
    if params.year_from and params.year_to:
        clauses.append("FIRST_PDATE:[%d-01-01 TO %d-12-31]" % (params.year_from, params.year_to))
    elif params.year_from:
        clauses.append("FIRST_PDATE:[%d-01-01 TO 2099-12-31]" % params.year_from)
    elif params.year_to:
        clauses.append("FIRST_PDATE:[1900-01-01 TO %d-12-31]" % params.year_to)
    return " AND ".join(clauses)


def parse_epmc_item(item) -> dict | None:
    if not isinstance(item, dict):
        return None
    info = item.get("journalInfo") if isinstance(item.get("journalInfo"), dict) else {}
    journal_obj = info.get("journal") if isinstance(info.get("journal"), dict) else {}
    authors = []
    author_list = item.get("authorList") if isinstance(item.get("authorList"), dict) else {}
    for entry in author_list.get("author") or []:
        if isinstance(entry, dict):
            name = str(entry.get("fullName") or "").strip() or " ".join(
                p for p in (str(entry.get("lastName") or "").strip(), str(entry.get("initials") or "").strip()) if p)
            if name:
                authors.append(name)
        elif isinstance(entry, str) and entry.strip():
            authors.append(entry.strip())
    if not authors and item.get("authorString"):
        authors = [p.strip() for p in str(item["authorString"]).split(",") if p.strip()]
    pub_types = item.get("pubTypeList") if isinstance(item.get("pubTypeList"), dict) else {}
    raw_types = pub_types.get("pubType") or []
    if isinstance(raw_types, str):
        raw_types = [raw_types]
    joined = " ".join(str(t) for t in raw_types).casefold()
    retracted = "retract" in joined
    corrections = item.get("commentCorrectionList") if isinstance(item.get("commentCorrectionList"), dict) else {}
    for entry in corrections.get("commentCorrection") or []:
        if isinstance(entry, dict) and "retract" in str(entry.get("type") or "").casefold():
            retracted = True
    hit = make_hit("europepmc", doi=item.get("doi") or item.get("DOI"), title=item.get("title"),
                   authors=authors, year=item.get("pubYear"), journal=journal_obj.get("title") or item.get("journalTitle"),
                   type="review" if "review" in joined else ("article" if joined else ""),
                   language=item.get("language"), abstract=item.get("abstractText"),
                   cited_by_count=item.get("citedByCount"), is_retracted=retracted,
                   volume=info.get("volume"), issue=info.get("issue"), pages=item.get("pageInfo"),
                   source_url=("https://europepmc.org/article/%s/%s" % (item.get("source") or "MED", item.get("id")))
                   if item.get("id") else "")
    if hit["doi"] and not hit["source_url"]:
        hit["source_url"] = "https://doi.org/" + hit["doi"]
    return hit


__all__ = ["OPENALEX_SELECT", "S2_FIELDS", "clean", "crossref_names", "crossref_retracted",
           "crossref_year", "epmc_query", "lucene_safe", "make_hit", "normalize_type",
           "openalex_types", "parse_abstract_inverted_index", "parse_crossref_item",
           "parse_epmc_item", "parse_openalex_work", "parse_s2_paper", "strip_markup",
           "to_float", "to_int"]
