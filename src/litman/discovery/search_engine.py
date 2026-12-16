"""多源快速检索引擎（Wave 53）：并发抓取 → 合并去重 → 客观质量软过滤 → 落盘会话。

- :class:`SearchParams`：检索参数与边界归一化；:func:`build_cnki_query`：知网专业检索式。
- :func:`run_quick_search`：五源 L1 并发快检，写入会话库（``input_kind="search"``）。
- :func:`verify_ai_search_result`：AI 候选逐条**服务端强制验真**——幻觉永不
  ``confirmed``、撤稿强拦截，写入 ``input_kind="search_ai"``。

只走 L1 合法公开源（不碰影子库、不绕过验证码、不写用户 Zotero 数据）。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass

from ..text_utils import utc_now_iso
from .bib_record import (DOC_TYPES, compute_work_key, extract_first_author_family,
                         normalize_doi, normalize_external_ids)
from .search_parsers import clean, to_float, to_int
from .search_quality import (evaluate_quality, has_regular_journal, is_chinese, is_non_research,
                             is_recent, merge_hits, normalize_tier, quality_score, rank_hits)
from .search_sources import DEFAULT_TIMEOUT, SOURCE_NAMES, search_all_sources, verify_candidate_online

SEARCH_MODES = ("quick", "ai")
STANCES = ("seminal", "review", "support", "oppose", "recent")
DEFAULT_TARGET_COUNT, MAX_TARGET_COUNT = 40, 200
SEMINAL_CITED_THRESHOLD = 100

AI_REJECT_REASON = "未在权威学术库验真（疑似幻觉或题录偏差）"
AI_RETRACTED_REASON = "已撤稿（权威库核验拦截）"
AI_LOW_QUALITY_REASON = "AI 标记为低质量文献"
_UNVERIFIED_RESULT = {"verified": False, "source": "", "sources": [], "match_score": 0.0,
                      "retracted": False, "record": None, "detail": "权威学术库没有匹配记录"}

_ZH_LANGUAGE = {"zh", "zho", "chi", "chinese", "cn", "中文", "汉语"}
_EN_LANGUAGE = {"en", "eng", "english", "英文", "英语"}
_SOURCE_ALIASES = {"oa": "openalex", "open_alex": "openalex", "s2": "semantic_scholar",
                   "semanticscholar": "semantic_scholar", "semantic-scholar": "semantic_scholar",
                   "epmc": "europepmc", "europe_pmc": "europepmc", "europe-pmc": "europepmc",
                   "pub_scholar": "pubscholar", "ps": "pubscholar"}
_AI_LOW_FLAGS = {"low", "低", "低质", "low_quality", "low-quality", "weak", "可疑"}
_STANCE_ALIASES = {"seminal": "seminal", "经典": "seminal", "奠基": "seminal", "经典高引": "seminal",
                   "review": "review", "综述": "review", "review_article": "review",
                   "support": "support", "支持": "support", "支持性": "support", "正面": "support",
                   "oppose": "oppose", "反对": "oppose", "质疑": "oppose", "争议": "oppose",
                   "rebuttal": "oppose", "recent": "recent", "最新": "recent", "近期": "recent",
                   "新近": "recent", "前沿": "recent"}
_DOC_TYPE_BY_TYPE = {"preprint": "PREPRINT", "dissertation": "THESIS", "thesis": "THESIS",
                     "book": "BOOK", "chapter": "CHAPTER", "conference": "CONFERENCE"}


# --------------------------------------------------------------------------- #
# 参数
# --------------------------------------------------------------------------- #
def _coerce_year(value, name: str) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise ValueError("%s 不合法：%r" % (name, value))
    try:
        year = int(value)
    except (TypeError, ValueError):
        raise ValueError("%s 不合法：%r" % (name, value)) from None
    if not 1000 <= year <= 2999:
        raise ValueError("%s 超出合理范围：%d" % (name, year))
    return year


def _coerce_target(value) -> int:
    if isinstance(value, bool) or value is None:
        return DEFAULT_TARGET_COUNT
    try:
        count = int(value)
    except (TypeError, ValueError):
        return DEFAULT_TARGET_COUNT
    return max(1, min(MAX_TARGET_COUNT, count))


def _normalize_language(value) -> str:
    key = str(value or "").strip().casefold()
    if key in _ZH_LANGUAGE:
        return "zh"
    if key in _EN_LANGUAGE:
        return "en"
    return "bilingual"


def _normalize_sources(value) -> list:
    if value is None:
        return list(SOURCE_NAMES)
    if isinstance(value, str):
        raw = value.replace(";", ",").replace("|", ",").split(",")
    elif isinstance(value, (list, tuple, set)):
        raw = list(value)
    else:
        raw = []
    names: list = []
    for item in raw:
        key = str(item or "").strip().casefold().replace(" ", "_")
        key = _SOURCE_ALIASES.get(key, key)
        if key in SOURCE_NAMES and key not in names:
            names.append(key)
    return names or list(SOURCE_NAMES)


@dataclass
class SearchParams:
    """一次检索的全部参数；``__post_init__`` 负责归一化与越界拦截。"""
    query: str
    mode: str = "quick"
    year_from: int | None = None
    year_to: int | None = None
    work_types: str = "research_review"
    language: str = "bilingual"
    quality_tier: str = "standard"
    target_count: int = DEFAULT_TARGET_COUNT
    author: str = ""
    journal: str = ""
    sources: list | None = None

    def __post_init__(self) -> None:
        self.query = clean(self.query)
        if not self.query:
            raise ValueError("检索词不能为空")
        self.mode = str(self.mode or "quick").strip().casefold() or "quick"
        if self.mode not in SEARCH_MODES:
            raise ValueError("未知的检索模式：%s" % self.mode)
        self.year_from = _coerce_year(self.year_from, "year_from")
        self.year_to = _coerce_year(self.year_to, "year_to")
        if self.year_from and self.year_to and self.year_from > self.year_to:
            raise ValueError("年份区间不合法：year_from 不能大于 year_to")
        self.work_types = clean(self.work_types) or "research_review"
        self.language = _normalize_language(self.language)
        self.quality_tier = normalize_tier(self.quality_tier)
        self.target_count = _coerce_target(self.target_count)
        self.author = clean(self.author)
        self.journal = clean(self.journal)
        self.sources = _normalize_sources(self.sources)

    def to_dict(self) -> dict:
        return {"query": self.query, "mode": self.mode, "year_from": self.year_from,
                "year_to": self.year_to, "work_types": self.work_types,
                "language": self.language, "quality_tier": self.quality_tier,
                "target_count": self.target_count, "author": self.author,
                "journal": self.journal, "sources": list(self.sources or [])}


def ensure_params(params) -> SearchParams:
    if isinstance(params, SearchParams):
        return params
    if isinstance(params, dict):
        return SearchParams(**params)
    raise TypeError("params 必须是 SearchParams 或 dict")


# --------------------------------------------------------------------------- #
# 知网专业检索式
# --------------------------------------------------------------------------- #
def _cnki_literal(value) -> str:
    return " ".join(str(value or "").replace("'", " ").replace("’", " ").split())


def _safe_year(value) -> int | None:
    year = to_int(value)
    return year if (year is not None and 1000 <= year <= 2999) else None


def build_cnki_query(query, author="", journal="", year_from=None, year_to=None) -> str:
    """生成知网专业检索组合式：``SU%='主题' AND AU='作者' AND JN='来源' AND YE…``。"""
    topic = _cnki_literal(query)
    if not topic:
        return ""
    parts = ["SU%%='%s'" % topic]
    for field, value in (("AU", author), ("JN", journal)):
        text = _cnki_literal(value)
        if text:
            parts.append("%s='%s'" % (field, text))
    start, end = _safe_year(year_from), _safe_year(year_to)
    if start and end and start > end:
        start, end = end, start
    if start and end:
        parts.append("YE=%d" % start if start == end else "YE BETWEEN ('%d','%d')" % (start, end))
    elif start:
        parts.append("YE>='%d'" % start)
    elif end:
        parts.append("YE<='%d'" % end)
    return " AND ".join(parts)


# --------------------------------------------------------------------------- #
# 行与 search_info 构造
# --------------------------------------------------------------------------- #
def _kind_and_doc_type(hit: dict) -> tuple[str, str]:
    kind = str(hit.get("type") or "").strip().casefold()
    doc_type = str(hit.get("doc_type") or "").strip().upper()
    if doc_type not in DOC_TYPES:
        doc_type = _DOC_TYPE_BY_TYPE.get(kind, "")
    if kind == "book":
        return "BOOK", doc_type or "BOOK"
    if kind == "chapter":
        return "CHAPTER", doc_type or "CHAPTER"
    if not doc_type:
        doc_type = "THESIS" if is_non_research(hit) else "JOURNAL"
    return "ARTICLE", doc_type


def _authors_of(value) -> list:
    if isinstance(value, str):
        text = value.replace("；", ";").replace("、", ";")
        return [part.strip() for part in text.split(";") if part.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _snippet(text, limit: int = 280) -> str:
    body = clean(text)
    return body if len(body) <= limit else body[:limit - 1].rstrip() + "…"


def _build_row(hit: dict, *, force_review: bool = False) -> dict:
    """hit（多源合并或权威库记录）→ 一条可落盘的 BibRecord 形状行。"""
    doi = normalize_doi(hit.get("doi")) or ""
    title = clean(hit.get("title"))
    authors = _authors_of(hit.get("authors"))
    ext_ids = normalize_external_ids(hit.get("external_ids"))
    retracted = bool(hit.get("is_retracted"))
    kind, doc_type = _kind_and_doc_type(hit)
    chinese_journal = is_chinese(hit) and has_regular_journal(hit) and not is_non_research(hit)
    if retracted or force_review:
        status, tier, decided_by = "review", "C", ""
    elif doi:
        status, tier, decided_by = "confirmed", "DIRECT", "direct_doi"
    elif chinese_journal and ext_ids:
        # 仅 PubScholar/无 DOI 学术库命中的合法中文期刊文章：沿用现有自动确认口径。
        status, tier, decided_by = "confirmed", "A", "auto"
    else:
        status, tier, decided_by = "review", "C", ""
    search_sources = [str(s) for s in (hit.get("search_sources") or []) if s]
    primary_source = str(hit.get("source") or (search_sources[0] if search_sources else "search"))
    row = {
        "doi": doi or None, "title": title,
        "first_author_family": extract_first_author_family(authors) or None,
        "authors": authors, "year": to_int(hit.get("year")), "kind": kind,
        "journal": clean(hit.get("journal")),
        "volume": str(hit.get("volume") or "").strip(),
        "issue": str(hit.get("issue") or "").strip(),
        "pages": str(hit.get("pages") or "").strip(),
        "confirmation_status": status, "decided_by": decided_by, "source": primary_source,
        "tier": tier, "raw_citation": title, "external_ids": dict(ext_ids),
        "source_url": str(hit.get("source_url") or "").strip(), "doc_type": doc_type,
        "degree": str(hit.get("degree") or "").strip(),
        "institution": str(hit.get("institution") or "").strip(),
        "language": str(hit.get("language") or "").strip(),
    }
    row["work_key"] = compute_work_key(row)
    return row


def _search_info(hit: dict, *, stance: str, ai_reason: str, verified_by: str,
                 quality_filtered: bool, quality_reason: str, score: int, tier: str) -> dict:
    sources = [str(s) for s in (hit.get("search_sources") or [hit.get("source")]) if s]
    return {
        "stance": stance, "quality_score": int(score),
        "quality_filtered": bool(quality_filtered), "quality_filter_reason": quality_reason,
        "quality_tier": tier, "is_retracted": bool(hit.get("is_retracted")),
        "venue_if": to_float(hit.get("venue_if")), "h_index": to_int(hit.get("h_index")),
        "fwci": to_float(hit.get("fwci")),
        "cited_by_count": to_int(hit.get("cited_by_count")) or 0,
        "influential_citations": to_int(hit.get("influential_citations")) or 0,
        "abstract_snippet": _snippet(hit.get("abstract")), "ai_reason": ai_reason,
        "verified_by": verified_by, "search_sources": sources,
    }


def _quick_stance(hit: dict, now_year=None) -> str:
    if (to_int(hit.get("cited_by_count")) or 0) >= SEMINAL_CITED_THRESHOLD:
        return "seminal"
    if str(hit.get("type") or "").strip().casefold() == "review":
        return "review"
    if is_recent(hit, now_year):
        return "recent"
    return ""


# --------------------------------------------------------------------------- #
# 元数据与落盘
# --------------------------------------------------------------------------- #
def _timeout_of(settings) -> float:
    if isinstance(settings, dict):
        try:
            timeout = float(settings.get("search_timeout"))
            if timeout > 0:
                return timeout
        except (TypeError, ValueError):
            pass
    return DEFAULT_TIMEOUT


def _emit(progress_cb, event: dict) -> None:
    if progress_cb is not None:
        try:
            progress_cb(event)
        except Exception:  # noqa: BLE001 - 进度回调坏了不影响检索
            pass


def _base_meta(params: SearchParams, infos: list, *, mode: str, summary: str = "",
               cnki_query: str = "") -> dict:
    stance_counts = {key: 0 for key in STANCES}
    stance_counts["none"] = 0
    for info in infos:
        stance = str(info.get("stance") or "")
        stance_counts[stance if stance in STANCES else "none"] += 1
    passed = sum(1 for info in infos if not info.get("quality_filtered"))
    retracted = sum(1 for info in infos if info.get("is_retracted"))
    verified = sum(1 for info in infos if str(info.get("verified_by") or "") not in ("", "unverified"))
    return {
        "mode": mode, "query": params.query, "summary": summary,
        "cnki_query": cnki_query or build_cnki_query(
            params.query, params.author, params.journal, params.year_from, params.year_to),
        "quality_tier": params.quality_tier, "stance_counts": stance_counts,
        "quality_counts": {"total": len(infos), "passed": passed,
                           "filtered": len(infos) - passed, "retracted": retracted},
        "verified_counts": {"verified": verified, "unverified": len(infos) - verified},
        "generated_at": utc_now_iso(),
    }


def _persist(store, *, input_kind: str, source_name: str, params: SearchParams, meta: dict,
             rows: list, infos: list) -> dict:
    session_id = store.create_session(
        [], input_kind=input_kind, source_name=source_name, resumable=False,
        options={"search_meta": meta, "search_params": params.to_dict()})
    store.append_file_records(session_id, rows, search_infos=infos, display_name=source_name)
    return store.finalize_session(session_id)


# --------------------------------------------------------------------------- #
# 快速检索
# --------------------------------------------------------------------------- #
def run_quick_search(params, *, store, settings=None, progress_cb=None, http_get=None,
                     http_get_json=None, now_year=None) -> dict:
    """五源 L1 并发快检 → 合并去重 → 三档软过滤 → 写入会话库并返回摘要。"""
    params = ensure_params(params)
    if store is None:
        raise ValueError("store 不能为空")
    raw_hits, statuses = search_all_sources(
        params, http_get=http_get, http_get_json=http_get_json,
        timeout=_timeout_of(settings), progress_cb=progress_cb)
    merged = merge_hits(raw_hits)
    ranked = rank_hits(merged, params.query, tier=params.quality_tier, now_year=now_year)
    passed = [hit for hit in ranked if not hit.get("quality_filtered")]
    filtered = [hit for hit in ranked if hit.get("quality_filtered")]
    selected = passed[:params.target_count] + filtered
    rows, infos = [], []
    for hit in selected:
        verified_by = "+".join(hit.get("search_sources") or [hit.get("source") or ""]) or ""
        rows.append(_build_row(hit))
        infos.append(_search_info(
            hit, stance=_quick_stance(hit, now_year), ai_reason="", verified_by=verified_by,
            quality_filtered=bool(hit.get("quality_filtered")),
            quality_reason=str(hit.get("quality_filter_reason") or ""),
            score=int(hit.get("quality_score") or 0), tier=params.quality_tier))
    meta = _base_meta(params, infos, mode="quick")
    meta["sources"] = {name: status.as_dict() for name, status in statuses.items()}
    meta["stats"] = {"raw": len(raw_hits), "merged": len(merged), "returned": len(rows),
                     "passed": len(passed), "filtered": len(filtered),
                     "truncated": max(0, len(passed) - params.target_count)}
    session = _persist(store, input_kind="search", source_name="文献检索：%s" % params.query[:40],
                       params=params, meta=meta, rows=rows, infos=infos)
    return {"ok": True, "session_id": session["session_id"], "session": session,
            "search_meta": meta, "sources": meta["sources"], "stats": meta["stats"],
            "cnki_query": meta["cnki_query"]}


# --------------------------------------------------------------------------- #
# AI 候选服务端强制验真
# --------------------------------------------------------------------------- #
def _normalize_stance(value) -> str:
    return _STANCE_ALIASES.get(str(value or "").strip().casefold(), "")


def _ai_items(parsed_ai) -> tuple:
    if isinstance(parsed_ai, list):
        return parsed_ai, "", ""
    if not isinstance(parsed_ai, dict):
        return [], "", ""
    items = parsed_ai.get("items") or parsed_ai.get("results") or parsed_ai.get("references") or []
    if not isinstance(items, list):
        items = []
    return items, clean(parsed_ai.get("summary")), clean(parsed_ai.get("cnki_query"))


def _verify_item(item: dict, http_get, http_get_json, timeout: float) -> dict:
    title, doi = clean(item.get("title")), str(item.get("doi") or "").strip()
    year, authors = to_int(item.get("year")), item.get("authors")
    if isinstance(authors, (list, tuple)):
        authors = [str(a) for a in authors if str(a).strip()] or None
    elif authors is not None:
        authors = str(authors).strip() or None
    try:
        return verify_candidate_online(title, doi=doi, year=year, authors=authors,
                                       http_get=http_get, http_get_json=http_get_json,
                                       timeout=timeout)
    except Exception:  # noqa: BLE001 - 单条异常按"未验真"处理，绝不拖垮整批
        return {"verified": False, "source": "", "sources": [], "match_score": 0.0,
                "retracted": False, "record": None, "detail": "验真过程异常"}


def _ai_row_and_info(item: dict, result: dict, params: SearchParams, now_year=None) -> tuple:
    stance = _normalize_stance(item.get("stance"))
    ai_reason = clean(item.get("ai_reason") or item.get("reason") or item.get("note"))[:500]
    flag = str(item.get("ai_quality_flag") or item.get("quality_flag") or "").strip().casefold()
    ai_low = flag in _AI_LOW_FLAGS
    title, year = clean(item.get("title")), to_int(item.get("year"))
    doi = normalize_doi(item.get("doi")) or ""
    authors = _authors_of(item.get("authors"))
    verified, retracted = bool(result.get("verified")), bool(result.get("retracted"))
    if verified:
        hit = dict(result.get("record") or {})
        hit["title"] = hit.get("title") or title
        hit["doi"] = hit.get("doi") or doi or None
        hit["year"] = hit.get("year") or year
        hit["authors"] = list(hit.get("authors") or authors)
        hit["is_retracted"] = bool(hit.get("is_retracted") or retracted)
        hit["search_sources"] = list(result.get("sources") or [])
        hit["source"] = str(hit.get("source") or result.get("source") or "search")
        if retracted:
            filtered, reason, score = True, AI_RETRACTED_REASON, 0
        else:
            filtered, reason = evaluate_quality(hit, params.quality_tier, now_year=now_year)
            score = quality_score(hit)
            if not filtered and ai_low:
                filtered, reason = True, AI_LOW_QUALITY_REASON
        verified_by = str(result.get("source") or "+".join(result.get("sources") or [])) or "verified"
        row = _build_row(hit, force_review=retracted)
    else:
        hit = {"title": title, "doi": doi or None, "year": year, "authors": authors,
               "journal": clean(item.get("journal")), "type": "article", "source": "ai",
               "is_retracted": False, "search_sources": []}
        filtered, reason, score, verified_by = True, AI_REJECT_REASON, 0, "unverified"
        row = _build_row(hit, force_review=True)
    info = _search_info(hit, stance=stance, ai_reason=ai_reason, verified_by=verified_by,
                        quality_filtered=filtered, quality_reason=reason, score=score,
                        tier=params.quality_tier)
    return row, info


def verify_ai_search_result(parsed_ai, params, *, store, settings=None, progress_cb=None,
                            http_get=None, http_get_json=None, now_year=None) -> dict:
    """对 AI 候选逐条强制验真并落盘；未验真/撤稿一律不 ``confirmed``。"""
    params = ensure_params(params)
    if store is None:
        raise ValueError("store 不能为空")
    items, summary, cnki_query = _ai_items(parsed_ai)
    timeout = _timeout_of(settings)
    results: list = [None] * len(items)
    total = len(items)
    if total:
        workers = max(1, min(4, total))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_map = {pool.submit(_verify_item, item if isinstance(item, dict) else {},
                                      http_get, http_get_json, timeout): index
                          for index, item in enumerate(items)}
            for done, future in enumerate(as_completed(future_map), start=1):
                index = future_map[future]
                try:
                    results[index] = future.result()
                except Exception:  # noqa: BLE001 - 兜底（_verify_item 已捕获）
                    results[index] = dict(_UNVERIFIED_RESULT)
                item = items[index] if isinstance(items[index], dict) else {}
                _emit(progress_cb, {"phase": "verify", "index": index, "done": done,
                                    "total": total, "title": clean(item.get("title")),
                                    "verified": bool(results[index].get("verified"))})
    rows, infos = [], []
    for index, raw_item in enumerate(items):
        item = raw_item if isinstance(raw_item, dict) else {}
        result = results[index] or {"verified": False}
        row, info = _ai_row_and_info(item, result, params, now_year)
        rows.append(row)
        infos.append(info)
    meta = _base_meta(params, infos, mode="ai", summary=summary, cnki_query=cnki_query)
    meta["stats"] = {"items": len(rows),
                     "verified": meta["verified_counts"]["verified"],
                     "unverified": meta["verified_counts"]["unverified"],
                     "passed": meta["quality_counts"]["passed"],
                     "filtered": meta["quality_counts"]["filtered"],
                     "retracted": meta["quality_counts"]["retracted"]}
    session = _persist(store, input_kind="search_ai", source_name="AI 文献检索：%s" % params.query[:40],
                       params=params, meta=meta, rows=rows, infos=infos)
    return {"ok": True, "session_id": session["session_id"], "session": session,
            "search_meta": meta, "summary": summary, "cnki_query": meta["cnki_query"],
            "stats": meta["stats"]}


__all__ = ["AI_LOW_QUALITY_REASON", "AI_REJECT_REASON", "AI_RETRACTED_REASON",
           "DEFAULT_TARGET_COUNT", "MAX_TARGET_COUNT", "SEARCH_MODES", "SEMINAL_CITED_THRESHOLD",
           "STANCES", "SearchParams", "build_cnki_query", "ensure_params", "run_quick_search",
           "verify_ai_search_result"]
