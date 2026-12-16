"""多源开放检索（L1 合法公开源）：OpenAlex / Semantic Scholar / Crossref / Europe PMC / PubScholar。

纯标准库 ``urllib.request`` + ``ThreadPoolExecutor``；HTTP 入口全部可注入
``http_get(url, headers, timeout) -> (status, body, error)`` 或
``http_get_json(url, headers, timeout) -> (status, payload, error)``，测试 100% 离线。
五源都是合法公开接口（PubScholar 复用 cn_sources 公益客户端）：不碰影子库、不读账号
Cookie、不绕过验证码（验证码/登录页只回 ``captcha_required`` 并停止）。单源超时 / 429 /
HTTP 异常折算进 :class:`SourceStatus`，绝不拖垮其它源。解析内核在 ``search_parsers``，
HTTP 底层在 ``search_http``，单条验真在 ``search_verify``，本模块统一对上层暴露接口。
"""
from __future__ import annotations

import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from ..env_lookup import first_env
from ..text_utils import has_cjk
from . import search_parsers as _p
from .cn_sources import (PubScholarClient, STATE_CAPTCHA, STATE_EMPTY, STATE_HTTP_ERROR,
                         STATE_LOGIN, STATE_OK, STATE_RATE_LIMITED, STATE_SKIPPED,
                         STATE_TRANSPORT_ERROR)
from .search_http import (DEFAULT_TIMEOUT, MAX_BODY, USER_AGENT, attach_openalex_venues,
                          default_http_get, http_get_json)
from .search_http import call_json as _call_json
from .search_parsers import OPENALEX_SELECT, S2_FIELDS, parse_abstract_inverted_index
from .search_verify import (DOI_TITLE_MIN, VERIFY_TITLE_THRESHOLD, normalize_title,
                            title_match_score, verify_candidate_online)

STATUS_OK, STATUS_EMPTY = "ok", "empty"
STATUS_RATE_LIMITED, STATUS_TIMEOUT = "rate_limited", "timeout"
STATUS_CAPTCHA, STATUS_ERROR, STATUS_SKIPPED = "captcha_required", "error", "skipped"
SOURCE_STATUSES = (STATUS_OK, STATUS_EMPTY, STATUS_RATE_LIMITED, STATUS_TIMEOUT,
                   STATUS_CAPTCHA, STATUS_ERROR, STATUS_SKIPPED)
SOURCE_NAMES = ("openalex", "semantic_scholar", "crossref", "europepmc", "pubscholar")


@dataclass
class SourceStatus:
    """单个检索源的结构化结果状态（只用状态码表达，绝不抛异常）。"""
    source: str
    status: str = STATUS_EMPTY
    count: int = 0
    http_status: int | None = None
    detail: str = ""
    elapsed_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    def as_dict(self) -> dict:
        return {"source": self.source, "status": self.status, "count": self.count,
                "http_status": self.http_status, "detail": self.detail, "elapsed_ms": self.elapsed_ms}


def _classify(source: str, status, error: str, *, count: int = 0, detail: str = "",
              started: float | None = None) -> SourceStatus:
    elapsed = int((time.monotonic() - started) * 1000) if started else 0
    error = str(error or "")
    if error == "captcha":
        return SourceStatus(source, STATUS_CAPTCHA, 0, status, detail or "命中人机验证页：需人工处理，程序不绕过", elapsed)
    if error == "timeout":
        return SourceStatus(source, STATUS_TIMEOUT, 0, status, detail or "请求超时", elapsed)
    if status is None:
        return SourceStatus(source, STATUS_ERROR, 0, None, detail or ("传输层失败（%s）" % (error or "unknown")), elapsed)
    if status == 429:
        return SourceStatus(source, STATUS_RATE_LIMITED, 0, 429, detail or "HTTP 429：已限流，稍后再试", elapsed)
    if status != 200:
        return SourceStatus(source, STATUS_ERROR, 0, status, detail or ("HTTP %d" % status), elapsed)
    if count > 0:
        return SourceStatus(source, STATUS_OK, count, status, detail or ("命中 %d 条" % count), elapsed)
    return SourceStatus(source, STATUS_EMPTY, 0, status, detail or "没有命中条目", elapsed)


# ----- OpenAlex（主力） ------------------------------------------------------ #
def _openalex_source_id(journal: str, http_get, get_json, timeout: float) -> str:
    url = "https://api.openalex.org/sources?" + urllib.parse.urlencode(
        {"search": journal, "per-page": "1", "select": "id,display_name"})
    status, payload, _e = _call_json(url, http_get, get_json, timeout)
    if status == 200 and isinstance(payload, dict) and payload.get("results"):
        first = payload["results"][0]
        if isinstance(first, dict):
            return str(first.get("id") or "").rsplit("/", 1)[-1]
    return ""


def _openalex_url(params, source_id: str = "", extra_search: str = "") -> str:
    filters = []
    if params.year_from:
        filters.append("from_publication_date:%d-01-01" % params.year_from)
    if params.year_to:
        filters.append("to_publication_date:%d-12-31" % params.year_to)
    types = _p.openalex_types(params.work_types)
    if types:
        filters.append("type:" + types)
    if params.author:
        filters.append("raw_author_name.search:" + params.author)
    if source_id:
        filters.append("primary_location.source.id:" + source_id)
    query = {"search": " ".join(x for x in (params.query, extra_search) if x),
             "per-page": str(min(50, max(10, int(params.target_count)))), "select": OPENALEX_SELECT}
    if filters:
        query["filter"] = ",".join(filters)
    return "https://api.openalex.org/works?" + urllib.parse.urlencode(query, safe=":|,/.>")


def search_openalex(params, *, http_get=None, http_get_json=None, timeout: float = DEFAULT_TIMEOUT) -> tuple:
    started = time.monotonic()
    source_id = _openalex_source_id(params.journal, http_get, http_get_json, timeout) if params.journal else ""
    extra = params.journal if (params.journal and not source_id) else ""
    status, payload, error = _call_json(_openalex_url(params, source_id, extra), http_get, http_get_json, timeout)
    hits: list = []
    if status == 200 and isinstance(payload, dict):
        for item in payload.get("results") or []:
            hit = _p.parse_openalex_work(item)
            if hit and (hit.get("title") or hit.get("doi")):
                hits.append(hit)
        attach_openalex_venues(hits, http_get, http_get_json, timeout)
    return hits, _classify("openalex", status, error, count=len(hits), started=started)


# ----- Semantic Scholar / Crossref / Europe PMC ------------------------------ #
def search_semantic_scholar(params, *, http_get=None, http_get_json=None,
                            timeout: float = DEFAULT_TIMEOUT) -> tuple:
    started = time.monotonic()
    query = {"query": params.query, "limit": str(min(100, max(10, int(params.target_count)))),
             "fields": S2_FIELDS}
    if params.year_from or params.year_to:
        query["year"] = "%s-%s" % (params.year_from or "", params.year_to or "")
    url = "https://api.semanticscholar.org/graph/v1/paper/search?" + urllib.parse.urlencode(query, safe=",-")
    headers = {}
    key = first_env("S2_API_KEY")  # 统一 env_lookup；不落日志
    if key:
        headers["x-api-key"] = key
    status, payload, error = _call_json(url, http_get, http_get_json, timeout, headers)
    hits: list = []
    if status == 200 and isinstance(payload, dict):
        for item in payload.get("data") or []:
            hit = _p.parse_s2_paper(item)
            if hit and (hit.get("title") or hit.get("doi")):
                hits.append(hit)
    return hits, _classify("semantic_scholar", status, error, count=len(hits), started=started)


def search_crossref(params, *, http_get=None, http_get_json=None, timeout: float = DEFAULT_TIMEOUT) -> tuple:
    started = time.monotonic()
    query = {"query.bibliographic": params.query, "rows": str(min(100, max(10, int(params.target_count))))}
    if params.author:
        query["query.author"] = params.author
    if params.journal:
        query["query.container-title"] = params.journal
    filters = []
    if params.year_from:
        filters.append("from-pub-date:%d-01-01" % params.year_from)
    if params.year_to:
        filters.append("until-pub-date:%d-12-31" % params.year_to)
    wt = str(params.work_types or "research_review").strip().casefold()
    if wt in ("research_review", "research"):
        filters.append("type:journal-article")
    elif wt not in ("", "all", "*"):
        types = [t.strip() for t in wt.replace(";", ",").split(",") if t.strip()]
        if types:
            filters.append("type:" + types[0])
    if filters:
        query["filter"] = ",".join(filters)
    url = "https://api.crossref.org/works?" + urllib.parse.urlencode(query, safe=":,/-")
    status, payload, error = _call_json(url, http_get, http_get_json, timeout)
    hits: list = []
    if status == 200 and isinstance(payload, dict):
        message = payload.get("message") if isinstance(payload.get("message"), dict) else {}
        for item in message.get("items") or []:
            hit = _p.parse_crossref_item(item)
            if hit and (hit.get("title") or hit.get("doi")):
                hits.append(hit)
    return hits, _classify("crossref", status, error, count=len(hits), started=started)


def search_europepmc(params, *, http_get=None, http_get_json=None, timeout: float = DEFAULT_TIMEOUT) -> tuple:
    started = time.monotonic()
    query = {"query": _p.epmc_query(params), "format": "json", "resultType": "core",
             "pageSize": str(min(100, max(10, int(params.target_count))))}
    url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + urllib.parse.urlencode(query)
    status, payload, error = _call_json(url, http_get, http_get_json, timeout)
    hits: list = []
    if status == 200 and isinstance(payload, dict):
        result_list = payload.get("resultList") if isinstance(payload.get("resultList"), dict) else {}
        for item in result_list.get("result") or []:
            hit = _p.parse_epmc_item(item)
            if hit and (hit.get("title") or hit.get("doi")):
                hits.append(hit)
    return hits, _classify("europepmc", status, error, count=len(hits), started=started)


# ----- PubScholar（中文，复用 cn_sources 合法公益查询客户端） ------------------ #
_PUB_STATE_MAP = {STATE_OK: STATUS_OK, STATE_EMPTY: STATUS_EMPTY, STATE_RATE_LIMITED: STATUS_RATE_LIMITED,
                  STATE_CAPTCHA: STATUS_CAPTCHA, STATE_LOGIN: STATUS_CAPTCHA,
                  STATE_TRANSPORT_ERROR: STATUS_ERROR, STATE_HTTP_ERROR: STATUS_ERROR,
                  STATE_SKIPPED: STATUS_SKIPPED}


def search_pubscholar(params, *, http_get=None, http_get_json=None,
                      timeout: float = DEFAULT_TIMEOUT, client=None) -> tuple:
    started = time.monotonic()
    ms = lambda: int((time.monotonic() - started) * 1000)  # noqa: E731
    if str(params.language or "").casefold() not in ("bilingual", "zh"):
        return [], SourceStatus("pubscholar", STATUS_SKIPPED, detail="当前语言设置不检索 PubScholar", elapsed_ms=ms())
    if not has_cjk(params.query):
        return [], SourceStatus("pubscholar", STATUS_SKIPPED, detail="非中文检索词：PubScholar 仅用于中文文献", elapsed_ms=ms())
    client = client or PubScholarClient(http_get=http_get, timeout=timeout,
                                        max_results=min(50, max(10, int(params.target_count))))
    try:
        candidates = client.search(params.query, author=params.author,
                                   year=params.year_from if params.year_from == params.year_to else None)
    except Exception as exc:  # noqa: BLE001 - 单源异常绝不外抛
        return [], SourceStatus("pubscholar", STATUS_ERROR, 0, None, type(exc).__name__, ms())
    state = getattr(client, "last_state", None)
    code = getattr(state, "code", STATE_EMPTY) if state else STATE_EMPTY
    detail = str(getattr(state, "detail", "") or "") if state else ""
    http_status = getattr(state, "http_status", None) if state else None
    mapped = _PUB_STATE_MAP.get(code, STATUS_ERROR)
    if code == STATE_LOGIN:
        detail = "需要登录：%s" % (detail or "登录页")
    hits: list = []
    for cand in candidates or []:
        pid = str(getattr(cand, "pubscholar_id", "") or "").strip()
        hits.append(_p.make_hit(
            "pubscholar", doi=getattr(cand, "doi", None), title=getattr(cand, "title", ""),
            authors=list(getattr(cand, "authors", ()) or ()), year=getattr(cand, "year", None),
            journal=getattr(cand, "journal", ""), type="article", language="zh",
            external_ids={"pubscholar": pid} if pid else {},
            source_url=getattr(cand, "detail_url", "") or "", volume=getattr(cand, "volume", "") or "",
            issue=getattr(cand, "issue", "") or "", pages=getattr(cand, "pages", "") or "",
            doc_type="JOURNAL"))
    if mapped == STATUS_OK and not hits:
        mapped = STATUS_EMPTY
    if mapped == STATUS_OK and not detail:
        detail = "命中 %d 条" % len(hits)
    return hits, SourceStatus("pubscholar", mapped, len(hits), http_status, detail, ms())


# ----- 并发调度 -------------------------------------------------------------- #
_SOURCE_SEARCHERS = {"openalex": search_openalex, "semantic_scholar": search_semantic_scholar,
                     "crossref": search_crossref, "europepmc": search_europepmc,
                     "pubscholar": search_pubscholar}


def search_all_sources(params, *, http_get=None, http_get_json=None,
                       timeout: float = DEFAULT_TIMEOUT, progress_cb=None) -> tuple:
    """并发抓取多源 → ``(hits, {source: SourceStatus})``；单源故障严格隔离。"""
    names = [str(n).strip().casefold() for n in (params.sources or SOURCE_NAMES)]
    names = [n for n in dict.fromkeys(names) if n] or list(SOURCE_NAMES)

    def emit(event: dict) -> None:
        if progress_cb is not None:
            try:
                progress_cb(event)
            except Exception:  # noqa: BLE001 - 进度回调坏了不影响检索
                pass

    def run_one(name: str) -> tuple:
        started = time.monotonic()
        fn = _SOURCE_SEARCHERS.get(name)
        if fn is None:
            return [], SourceStatus(name, STATUS_SKIPPED, detail="未知检索源：%s" % name)
        try:
            got, status = fn(params, http_get=http_get, http_get_json=http_get_json, timeout=timeout)
            return list(got or []), status
        except Exception as exc:  # noqa: BLE001 - 一个源炸了绝不拖垮整体
            return [], SourceStatus(name, STATUS_ERROR, 0, None, "%s: %s" % (type(exc).__name__, exc),
                                    int((time.monotonic() - started) * 1000))

    hits, statuses = [], {}
    with ThreadPoolExecutor(max_workers=max(1, min(len(names), 5))) as pool:
        futures = [(name, pool.submit(run_one, name)) for name in names]
        for index, (name, future) in enumerate(futures, start=1):
            try:
                got, status = future.result()
            except Exception as exc:  # noqa: BLE001 - 兜底（run_one 已捕获）
                got, status = [], SourceStatus(name, STATUS_ERROR, detail=type(exc).__name__)
            hits.extend(got)
            statuses[name] = status
            emit({"phase": "source", "source": name, "status": status.status, "count": status.count,
                  "done": index, "total": len(names), "detail": status.detail})
    return hits, statuses


__all__ = [
    "DEFAULT_TIMEOUT", "DOI_TITLE_MIN", "MAX_BODY", "SOURCE_NAMES", "SOURCE_STATUSES",
    "STATUS_CAPTCHA", "STATUS_EMPTY", "STATUS_ERROR", "STATUS_OK", "STATUS_RATE_LIMITED",
    "STATUS_SKIPPED", "STATUS_TIMEOUT", "USER_AGENT", "SourceStatus", "VERIFY_TITLE_THRESHOLD",
    "default_http_get", "http_get_json", "normalize_title", "parse_abstract_inverted_index",
    "search_all_sources", "search_crossref", "search_europepmc", "search_openalex",
    "search_pubscholar", "search_semantic_scholar", "title_match_score", "verify_candidate_online",
]
