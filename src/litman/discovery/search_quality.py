"""跨源合并去重与客观质量筛查（Wave 53）。

- :func:`merge_hits`：规范化 DOI + 规范化标题双指纹合并，跨源保留最完整字段
  （最详摘要、最高 ``venue_if`` / ``h_index`` / ``fwci`` / 被引、撤稿逻辑或、
  合并 ``search_sources``）。
- :func:`evaluate_quality`：三档软过滤（``loose`` / ``standard`` / ``strict``）。
  **软过滤绝不删除条目**——只打 ``quality_filtered=True`` 与中文原因，条目本身
  原样保留。
- :func:`quality_score`：0–100 的客观质量分（纯指标推导，无人工权重调参）。
- :func:`rank_hits`：合并打分排序，硬不变量是「已通过在前、已筛除在后」，
  同组内按「相关度 + 质量分」综合降序。
"""
from __future__ import annotations

import math
import time

from ..text_utils import has_cjk
from .bib_record import normalize_doi
from .search_parsers import clean, to_float, to_int
from .search_verify import normalize_title, title_match_score

QUALITY_TIERS = ("loose", "standard", "strict")
DEFAULT_QUALITY_TIER = "standard"

#: 非研究正文的类型（学位论文、撤稿声明、社论、来信、数据集、勘误等）。
NON_RESEARCH_TYPES = ("dissertation", "thesis", "paratext", "erratum", "editorial",
                      "letter", "dataset", "preface", "book-review", "retraction")

REASON_RETRACTED = "已撤稿"
REASON_NON_RESEARCH = "学位论文或非研究正文"
REASON_BELOW_STANDARD = "影响指标低于标准门槛"
REASON_BELOW_STRICT = "未达到严选高影响门槛"

#: standard 档「近 2 年新发表」窗口（含今年与去年两个自然年）。
RECENT_YEAR_SPAN = 2

#: strict 档门槛。
STRICT_VENUE_IF, STRICT_FWCI, STRICT_CITED, STRICT_INFLUENTIAL = 6.0, 2.0, 80, 10
#: standard 档门槛。
STANDARD_VENUE_IF, STANDARD_FWCI, STANDARD_CITED, STANDARD_INFLUENTIAL = 2.0, 1.0, 15, 3

_PREPRINT_VENUE_HINTS = ("arxiv", "biorxiv", "medrxiv", "chinaxiv", "ssrn", "preprint",
                         "research square")
_TEXT_MERGE_FIELDS = ("title", "journal", "abstract", "language", "source_url", "volume",
                      "issue", "pages", "doc_type", "institution", "degree")
_MAX_MERGE_FIELDS = ("venue_if", "h_index", "fwci")
_COUNT_MERGE_FIELDS = ("cited_by_count", "influential_citations")


def normalize_tier(value) -> str:
    """档位归一化：不认识的值回落 ``standard``（默认精选）。"""
    key = str(value or "").strip().casefold()
    return key if key in QUALITY_TIERS else DEFAULT_QUALITY_TIER


def _current_year() -> int:
    return time.gmtime().tm_year


# --------------------------------------------------------------------------- #
# 客观质量评估
# --------------------------------------------------------------------------- #
def is_retracted(hit: dict) -> bool:
    return bool(hit.get("is_retracted"))


def is_non_research(hit: dict) -> bool:
    """学位论文 / 非研究正文判定（含中文 ``doc_type`` 与 ``degree`` 线索）。"""
    kind = str(hit.get("type") or "").strip().casefold()
    if kind in NON_RESEARCH_TYPES:
        return True
    doc_type = str(hit.get("doc_type") or "").strip().casefold()
    if doc_type in ("thesis", "dissertation", "degree") or "学位" in doc_type:
        return True
    return bool(str(hit.get("degree") or "").strip())


def is_chinese(hit: dict) -> bool:
    language = str(hit.get("language") or "").strip().casefold()
    if language in ("zh", "zho", "chi", "chinese", "中文"):
        return True
    return has_cjk(str(hit.get("title") or "")) or has_cjk(str(hit.get("journal") or ""))


def has_regular_journal(hit: dict) -> bool:
    """有正规期刊名（预印本平台的"刊名"与 preprint 类型不算）。"""
    journal = clean(hit.get("journal"))
    if not journal:
        return False
    lowered = journal.casefold()
    if any(token in lowered for token in _PREPRINT_VENUE_HINTS):
        return False
    return str(hit.get("type") or "").strip().casefold() != "preprint"


def is_recent(hit: dict, now_year: int | None = None) -> bool:
    year = to_int(hit.get("year"))
    if not year:
        return False
    current = int(now_year) if now_year else _current_year()
    return (current - RECENT_YEAR_SPAN + 1) <= year <= current + 1


def quality_score(hit: dict) -> int:
    """0–100 的客观质量分：被引 /  FWCI / 期刊影响 / h 指数 / 时效 / 完整度。"""
    if is_retracted(hit):
        return 0
    cited = to_int(hit.get("cited_by_count")) or 0
    influential = to_int(hit.get("influential_citations")) or 0
    fwci, venue_if, h_index = to_float(hit.get("fwci")), to_float(hit.get("venue_if")), to_int(hit.get("h_index"))
    score = min(30.0, 8.0 * math.log1p(max(0, cited)))
    score += min(15.0, 4.0 * math.log1p(max(0, influential)))
    if fwci is not None:
        score += min(15.0, max(0.0, fwci) * 7.5)
    if venue_if is not None:
        score += min(20.0, max(0.0, venue_if) * 2.5)
    if h_index is not None and h_index > 0:
        score += min(10.0, math.log10(h_index) * 4.0)
    if is_recent(hit):
        score += 3.0
    score += 2.0 if str(hit.get("abstract") or "").strip() else 0.0
    score += 2.0 if clean(hit.get("journal")) else 0.0
    score += 2.0 if normalize_doi(hit.get("doi")) else 0.0
    score += 1.0 if to_int(hit.get("year")) else 0.0
    if is_non_research(hit):
        score = min(score, 15.0)
    return int(round(max(0.0, min(100.0, score))))


def evaluate_quality(hit: dict, tier: str = DEFAULT_QUALITY_TIER, *,
                     now_year: int | None = None) -> tuple[bool, str]:
    """三档软过滤 → ``(quality_filtered, quality_filter_reason)``；通过时原因为空串。"""
    level = normalize_tier(tier)
    if is_retracted(hit):
        return True, REASON_RETRACTED
    if level == "loose":
        return False, ""
    if is_non_research(hit):
        return True, REASON_NON_RESEARCH
    venue_if, fwci = to_float(hit.get("venue_if")), to_float(hit.get("fwci"))
    cited = to_int(hit.get("cited_by_count")) or 0
    influential = to_int(hit.get("influential_citations")) or 0
    if level == "strict":
        if ((venue_if is not None and venue_if >= STRICT_VENUE_IF)
                or (fwci is not None and fwci >= STRICT_FWCI)
                or cited >= STRICT_CITED or influential >= STRICT_INFLUENTIAL):
            return False, ""
        return True, REASON_BELOW_STRICT
    if ((venue_if is not None and venue_if >= STANDARD_VENUE_IF)
            or (fwci is not None and fwci >= STANDARD_FWCI)
            or cited >= STANDARD_CITED or influential >= STANDARD_INFLUENTIAL):
        return False, ""
    if has_regular_journal(hit) and (is_recent(hit, now_year) or is_chinese(hit)):
        return False, ""
    return True, REASON_BELOW_STANDARD


# --------------------------------------------------------------------------- #
# 跨源合并去重
# --------------------------------------------------------------------------- #
def _type_rank(kind: str) -> int:
    return {"article": 5, "review": 4, "preprint": 3, "chapter": 2, "book": 2}.get(kind, 1)


def _absorb_hit(base: dict, other: dict) -> dict:
    """把 ``other`` 里更完整 / 更权威的字段并进 ``base``（只补强不覆盖弱值）。"""
    for key in _TEXT_MERGE_FIELDS:
        ours = clean(base.get(key))
        theirs = clean(other.get(key))
        if len(theirs) > len(ours):
            base[key] = theirs
    if _type_rank(str(other.get("type") or "")) > _type_rank(str(base.get("type") or "")):
        base["type"] = other.get("type")
    if len(other.get("authors") or []) > len(base.get("authors") or []):
        base["authors"] = [str(a).strip() for a in (other.get("authors") or []) if str(a).strip()]
    base["doi"] = normalize_doi(base.get("doi")) or normalize_doi(other.get("doi")) or ""
    base["year"] = to_int(base.get("year")) or to_int(other.get("year"))
    for key in ("source_url", "first_author_family"):
        if not str(base.get(key) or "").strip() and str(other.get(key) or "").strip():
            base[key] = other.get(key)
    for key in _MAX_MERGE_FIELDS:
        ours, theirs = to_float(base.get(key)), to_float(other.get(key))
        if theirs is not None and (ours is None or theirs > ours):
            base[key] = theirs
    for key in _COUNT_MERGE_FIELDS:
        base[key] = max(to_int(base.get(key)) or 0, to_int(other.get(key)) or 0)
    base["is_retracted"] = bool(base.get("is_retracted")) or bool(other.get("is_retracted"))
    ids = dict(base.get("external_ids") or {})
    for key, value in (other.get("external_ids") or {}).items():
        if value and not ids.get(key):
            ids[key] = value
    base["external_ids"] = ids
    return base


def _merge_group(rows: list) -> dict:
    base = dict(rows[0])
    base["doi"] = normalize_doi(base.get("doi")) or ""
    base["year"] = to_int(base.get("year"))
    base["authors"] = [str(a).strip() for a in (base.get("authors") or []) if str(a).strip()]
    base["external_ids"] = dict(base.get("external_ids") or {})
    base["cited_by_count"] = to_int(base.get("cited_by_count")) or 0
    base["influential_citations"] = to_int(base.get("influential_citations")) or 0
    base["is_retracted"] = bool(base.get("is_retracted"))
    sources: list = []
    for row in rows:
        for name in (row.get("search_sources") or [row.get("source")]):
            text = str(name or "").strip()
            if text and text not in sources:
                sources.append(text)
    for other in rows[1:]:
        _absorb_hit(base, other)
    base["h_index"] = to_int(base.get("h_index"))
    base["search_sources"] = sources
    base.pop("_oa_sid", None)
    return base


def merge_hits(hits) -> list:
    """双指纹（规范化 DOI + 规范化标题）合并去重，保持首次出现顺序。"""
    rows = [dict(raw) for raw in (hits or [])
            if isinstance(raw, dict)
            and (normalize_doi(raw.get("doi")) or str(raw.get("title") or "").strip())]
    parent = list(range(len(rows)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        root_a, root_b = find(left), find(right)
        if root_a != root_b:
            parent[max(root_a, root_b)] = min(root_a, root_b)

    doi_seen: dict = {}
    title_seen: dict = {}
    for position, row in enumerate(rows):
        doi = normalize_doi(row.get("doi"))
        if doi:
            if doi in doi_seen:
                union(doi_seen[doi], position)
            else:
                doi_seen[doi] = position
        title_key = normalize_title(row.get("title"))
        if len(title_key) >= 6:
            if title_key in title_seen:
                union(title_seen[title_key], position)
            else:
                title_seen[title_key] = position
    groups: dict = {}
    order: list = []
    for position, row in enumerate(rows):
        root = find(position)
        if root not in groups:
            groups[root] = []
            order.append(root)
        groups[root].append(row)
    return [_merge_group(groups[root]) for root in order]


# --------------------------------------------------------------------------- #
# 排序（软过滤硬不变量：通过的在前，筛除的在后）
# --------------------------------------------------------------------------- #
def _relevance_of(query: str, hit: dict) -> float:
    query_text = str(query or "").strip()
    if not query_text:
        return 0.5
    title = str(hit.get("title") or "")
    relevance = title_match_score(query_text, title)
    folded_query, folded_title = normalize_title(query_text), normalize_title(title)
    if folded_query and folded_query in folded_title:
        relevance = min(1.0, relevance + 0.1)
    authors = " ".join(str(a) for a in (hit.get("authors") or [])).casefold()
    if query_text.casefold() in authors:
        relevance = min(1.0, relevance + 0.05)
    return relevance


def rank_hits(hits, query: str = "", *, tier: str = DEFAULT_QUALITY_TIER,
              now_year: int | None = None) -> list:
    """给合并后的条目打上质量三件套并按不变量排序（不删除任何条目）。"""
    level = normalize_tier(tier)
    scored: list = []
    for position, raw in enumerate(hits or []):
        if not isinstance(raw, dict):
            continue
        hit = dict(raw)
        hit.pop("_oa_sid", None)
        filtered, reason = evaluate_quality(hit, level, now_year=now_year)
        score = quality_score(hit)
        relevance = _relevance_of(query, hit)
        hit["quality_score"] = score
        hit["quality_filtered"] = bool(filtered)
        hit["quality_filter_reason"] = reason
        scored.append((0 if not filtered else 1, -(relevance * 60.0 + score * 0.4),
                       -score, position, hit))
    scored.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
    return [item[4] for item in scored]


__all__ = [
    "DEFAULT_QUALITY_TIER", "NON_RESEARCH_TYPES", "QUALITY_TIERS", "REASON_BELOW_STANDARD",
    "REASON_BELOW_STRICT", "REASON_NON_RESEARCH", "REASON_RETRACTED", "RECENT_YEAR_SPAN",
    "evaluate_quality", "has_regular_journal", "is_chinese", "is_non_research", "is_recent",
    "is_retracted", "merge_hits", "normalize_tier", "quality_score", "rank_hits",
]
