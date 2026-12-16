"""单条候选在线验真（Wave 53 自 search_sources 拆出的内部辅助模块）。

``verify_candidate_online``：优先按规范化 DOI 精确查 OpenAlex + Crossref；未命中时按
题名 + 年份查两库，并要求高相似度（英文规范化匹配或 CJK 2-gram ≥ 0.88，年份差 ≤ 1）
才算验真通过。只访问 L1 合法公开接口，异常一律折算为“未验真”，绝不外抛。
"""
from __future__ import annotations

import difflib
import urllib.parse

from ..text_utils import fold, has_cjk
from ..validation.identity import cjk_title_similarity
from . import search_parsers as _p
from .bib_record import extract_first_author_family, normalize_doi
from .search_http import DEFAULT_TIMEOUT, attach_openalex_venues, call_json
from .search_parsers import OPENALEX_SELECT

VERIFY_TITLE_THRESHOLD, DOI_TITLE_MIN = 0.88, 0.55


def normalize_title(text) -> str:
    folded = fold(_p.strip_markup(text))
    return " ".join("".join(ch if (ch.isalnum() or "\u4e00" <= ch <= "\u9fff") else " "
                            for ch in folded).split())


def title_match_score(left, right) -> float:
    """英文规范化字符相似度 / 中文 2-gram 相似度（0–1）。"""
    a, b = normalize_title(left), normalize_title(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if has_cjk(a) or has_cjk(b):
        similarity = cjk_title_similarity(left, right)
        if similarity is not None:
            return float(similarity)
    return round(difflib.SequenceMatcher(None, a, b, autojunk=False).ratio(), 4)


def _openalex_by_doi(doi: str, http_get, get_json, timeout: float) -> dict | None:
    url = "https://api.openalex.org/works/doi:" + urllib.parse.quote(doi, safe="/")
    status, payload, _e = call_json(url, http_get, get_json, timeout)
    if status == 200 and isinstance(payload, dict) and payload.get("title"):
        hit = _p.parse_openalex_work(payload)
        if hit:
            attach_openalex_venues([hit], http_get, get_json, timeout)
        return hit
    return None


def _crossref_by_doi(doi: str, http_get, get_json, timeout: float) -> dict | None:
    url = "https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/")
    status, payload, _e = call_json(url, http_get, get_json, timeout)
    message = payload.get("message") if status == 200 and isinstance(payload, dict) else None
    if isinstance(message, dict) and (message.get("title") or message.get("DOI")):
        return _p.parse_crossref_item(message)
    return None


def _title_lookup(source: str, title: str, http_get, get_json, timeout: float) -> list:
    if source == "openalex":
        query = urllib.parse.urlencode({"search": title, "per-page": "5", "select": OPENALEX_SELECT})
        url = "https://api.openalex.org/works?" + query
    else:
        url = "https://api.crossref.org/works?" + urllib.parse.urlencode(
            {"query.bibliographic": title, "rows": "5"})
    status, payload, _e = call_json(url, http_get, get_json, timeout)
    hits: list = []
    if status != 200 or not isinstance(payload, dict):
        return hits
    if source == "openalex":
        for item in payload.get("results") or []:
            hit = _p.parse_openalex_work(item)
            if hit and hit.get("title"):
                hits.append(hit)
        attach_openalex_venues(hits, http_get, get_json, timeout)
        return hits
    message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
    for item in message.get("items") or []:
        hit = _p.parse_crossref_item(item)
        if hit and hit.get("title"):
            hits.append(hit)
    return hits


def _merge_verify_records(records: list) -> dict:
    """OpenAlex / Crossref 同一 DOI 的记录合成一份更完整的权威元数据。"""
    base = dict(records[0])
    for other in records[1:]:
        for key in ("title", "journal", "language", "abstract", "volume", "issue", "pages", "type", "source_url"):
            if len(str(other.get(key) or "")) > len(str(base.get(key) or "")):
                base[key] = other.get(key)
        if len(other.get("authors") or []) > len(base.get("authors") or []):
            base["authors"] = list(other.get("authors") or [])
        for key in ("venue_if", "h_index", "fwci"):
            if other.get(key) is not None and (base.get(key) is None or other.get(key) > base.get(key)):
                base[key] = other.get(key)
        for key in ("cited_by_count", "influential_citations"):
            base[key] = max(int(base.get(key) or 0), int(other.get(key) or 0))
        base["is_retracted"] = bool(base.get("is_retracted") or other.get("is_retracted"))
        for key in ("doi", "year"):
            if not base.get(key) and other.get(key):
                base[key] = other.get(key)
        merged_ids = dict(base.get("external_ids") or {})
        merged_ids.update(other.get("external_ids") or {})
        base["external_ids"] = merged_ids
    return base


def _pick_candidate(candidates: list, title: str, year, authors) -> tuple:
    best, best_score, best_rank = None, 0.0, (0.0, 0.0)
    wanted = authors if isinstance(authors, str) else " ".join(str(a) for a in (authors or []))
    family = str(extract_first_author_family(authors) or "").casefold() if authors else ""
    for cand in candidates or []:
        score = title_match_score(title, cand.get("title"))
        if score < VERIFY_TITLE_THRESHOLD:
            continue
        cand_year = cand.get("year")
        if year and cand_year and abs(int(cand_year) - int(year)) > 1:
            continue
        names = " ".join(str(a) for a in (cand.get("authors") or [])).casefold()
        bonus = 0.02 if (family and family in names) or (wanted and wanted.casefold() in names) else 0.0
        rank = (score + bonus, score)
        if best is None or rank > best_rank:
            best, best_score, best_rank = cand, score, rank
    return best, best_score


def verify_candidate_online(title, doi: str = "", year=None, authors=None, http_get=None, *,
                            http_get_json=None, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """单条候选强制验真：DOI 精确命中优先，未命中再按题名+年份高相似度匹配。"""
    title_text, doi_norm, year_int = _p.strip_markup(title), normalize_doi(doi), _p.to_int(year)
    records, sources = [], []
    if doi_norm:
        for source_name, lookup in (("openalex", _openalex_by_doi), ("crossref", _crossref_by_doi)):
            try:
                record = lookup(doi_norm, http_get, http_get_json, timeout)
            except Exception:  # noqa: BLE001
                record = None
            if not record:
                continue
            if title_text and title_match_score(title_text, record.get("title")) < DOI_TITLE_MIN:
                continue  # DOI 对应的题录与候选题名对不上：不当作命中
            sources.append(source_name)
            records.append(record)
    if records:
        primary = _merge_verify_records(records)
        retracted = any(bool(rec.get("is_retracted")) for rec in records)
        primary["is_retracted"] = retracted
        score = title_match_score(title_text, primary.get("title")) if title_text else 1.0
        joined = "+".join(sources)
        return {"verified": True, "source": joined, "sources": sources, "match_score": score,
                "retracted": retracted, "record": primary, "detail": "DOI 精确命中权威库（%s）" % joined}
    if title_text:
        for source_name in ("openalex", "crossref"):
            try:
                candidates = _title_lookup(source_name, title_text, http_get, http_get_json, timeout)
            except Exception:  # noqa: BLE001
                candidates = []
            best, score = _pick_candidate(candidates, title_text, year_int, authors)
            if best is not None:
                return {"verified": True, "source": source_name, "sources": [source_name],
                        "match_score": score, "retracted": bool(best.get("is_retracted")), "record": best,
                        "detail": "题名高相似度匹配（%.2f）" % score}
    return {"verified": False, "source": "", "sources": [], "match_score": 0.0, "retracted": False,
            "record": None, "detail": "权威学术库没有匹配记录"}


__all__ = ["DOI_TITLE_MIN", "VERIFY_TITLE_THRESHOLD", "normalize_title", "title_match_score",
           "verify_candidate_online"]
