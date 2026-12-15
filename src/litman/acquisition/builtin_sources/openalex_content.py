"""OpenAlex 官方全文托管（``content.openalex.org``）：绕过出版商 403 的合法副本。

为什么单独一个源：出版商站点常被 Cloudflare 拦成 403，而 OpenAlex 自己托管了一份
**合法授权**的全文。Works API 的 ``has_content.pdf`` / ``content_urls.pdf`` 就指向它。

两条硬约束：

* 需要 ``OPENALEX_API_KEY``：没有 Key 时 API 与全文托管都不提供服务，因此整源禁用
  （``SKIPPED_NO_KEY``），**零网络请求**，绝不伪造 Key；
* 产出的 URL **不含任何密钥**：Bearer 头由下载器按域名（``content.openalex.org``）
  附加，本模块只负责把干净 URL 交出去。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse

from ...env_lookup import first_env
from ..sources import (
    Candidate,
    SourceResult,
    _JsonSourceAdapter,
    _clean_doi_value,
    normalize_candidate_urls,
    rank_candidates,
    sanitize_url,
)

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "openalex_content",
    "display_name": "OpenAlex 官方全文托管",
    "version": "1.0",
    "description": "取 OpenAlex 官方托管的合法全文 PDF（content.openalex.org），"
                   "可绕开出版商反爬；需要 OPENALEX_API_KEY，Key 只走 Authorization 头。",
    "required_env": ["OPENALEX_API_KEY"],
    "optional_env": [],
    "homepage": "https://openalex.org",
}

OPENALEX_KEY_ENV = "OPENALEX_API_KEY"
CONTENT_NOTE = "openalex_content_pdf"
SELECT = "id,doi,has_content,content_urls"


class OpenAlexContentAdapter(_JsonSourceAdapter):
    """Works API → ``content_urls.pdf`` → 候选（URL 干净、无鉴权参数）。"""

    name = "openalex_content"
    default_base = "https://api.openalex.org"

    def __init__(self, transport, *, base_url: str | None = None,
                 api_key: str | None = None, enabled: bool = True) -> None:
        self.api_key = str(api_key if api_key is not None
                           else first_env((OPENALEX_KEY_ENV,))).strip()
        # 没 Key 就没法用：整源禁用，fetch() 也不会发请求。
        super().__init__(transport, base_url=base_url,
                         enabled=bool(enabled and self.api_key))

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not self.api_key:
            return SourceResult(self.name, "SKIPPED_NO_KEY", [],
                                "未配置 OPENALEX_API_KEY，未发起请求", skipped=True)
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")

        url = "%s/works/doi:%s?select=%s" % (
            self.base_url, urllib.parse.quote(doi, safe="/"), SELECT)
        # Key 只进请求头。
        payload, error, status = self._get_json(
            url, headers={"Authorization": "Bearer " + self.api_key})
        if error:
            return SourceResult(self.name, error, [], "OpenAlex 全文托管查询失败",
                                http_status=status)

        record = payload or {}
        returned = _clean_doi_value(record.get("doi"))
        if returned and returned.casefold() != doi.casefold():
            return SourceResult(self.name, "DOI_MISMATCH", [], "返回 DOI 与查询不一致")

        has_content = record.get("has_content")
        has_pdf = bool(has_content.get("pdf")) if isinstance(has_content, dict) else False
        content_urls = record.get("content_urls")
        pdf_url = ""
        if isinstance(content_urls, dict):
            pdf_url = str(content_urls.get("pdf") or "").strip()
        if not (has_pdf and pdf_url.startswith(("http://", "https://"))):
            return SourceResult(self.name, "NO_OA_CANDIDATE", [],
                                "OpenAlex 未托管该文献的 PDF")

        return SourceResult(self.name, "CANDIDATES", [
            Candidate(self.name, sanitize_url(pdf_url), doi=doi, note=CONTENT_NOTE)])


def create_source(context):
    """标准工厂：Key 经白名单读取（未配置时传空串 → 整源禁用）。"""
    return OpenAlexContentAdapter(context.transport,
                                  api_key=context.env(OPENALEX_KEY_ENV))


# --------------------------------------------------------------------------- #
# 批量预取（V2.4-T1）：一次请求问 50 条 DOI
#
# 为什么值得单独写：44 条 DOI 逐条问 openalex_content + openalex 会产生 60–88 次
# 独立往返（每次 0.5–3 秒），而 Works API 支持 `filter=doi:a|b|c` 一次拿 50 条。
# 一次批量 ≈ 2 秒，把"查源"从分钟级压到秒级。
#
# 安全：Key 只走 ``Authorization`` 头；返回的候选 URL 经 ``sanitize_url`` 且不含
# 任何凭证；批量失败（超时/断网/非 200）一律**安静返回空字典**，由单条回退链兜底。
# --------------------------------------------------------------------------- #
BATCH_SELECT = "id,doi,has_content,content_urls,best_oa_location,locations"
BATCH_SIZE = 50
_MAX_BODY = 4 * 1024 * 1024


def _get_json(transport, url: str, headers: dict | None) -> dict | None:
    """最小 JSON GET（只读、限长、异常返回 None）。"""
    if transport is None:
        return None
    try:
        response = transport.open_stream(
            url, {"Accept": "application/json", **(headers or {})})
    except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError):
        return None
    with response:
        if getattr(response, "status", 200) != 200:
            return None
        try:
            body = response.read(_MAX_BODY)
        except (OSError, ConnectionError):
            return None
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _locations_to_candidates(doi: str, work: dict) -> list:
    """``best_oa_location`` + ``locations`` → ``oa_pdf`` / ``oa_landing`` 候选。

    与 :class:`OpenAlexSourceAdapter` 同口径（PDF 直链优先），再统一归一化排序。
    """
    rows = []
    pools = [work.get("best_oa_location")] + list(work.get("locations") or ())
    for location in pools:
        if not isinstance(location, dict):
            continue
        pdf_url = str(location.get("pdf_url") or "").strip()
        landing = str(location.get("landing_page_url") or "").strip()
        if pdf_url.startswith(("http://", "https://")):
            rows.append(Candidate("openalex", sanitize_url(pdf_url), doi=doi, note="oa_pdf"))
        elif landing.startswith(("http://", "https://")):
            rows.append(Candidate("openalex", sanitize_url(landing), doi=doi,
                                  note="oa_landing"))
    return rank_candidates(normalize_candidate_urls(rows))


def batch_prefetch_openalex(dois, transport, *, api_key: str | None = None,
                            base_url: str = "https://api.openalex.org",
                            batch_size: int = BATCH_SIZE,
                            include_content: bool = True,
                            include_locations: bool = True,
                            should_stop=None, on_chunk=None) -> dict:
    """一次问一批 DOI，返回 ``{doi_lower: {"fast_candidates": [...], "fallback_candidates": [...]}}``。

    ``fast_candidates`` 只在有 Key、OpenAlex 真的托管了 PDF 时非空——它就是
    orchestrator 的"快车道"：命中即下载，其余 8 个源一个都不用问。
    """
    key = (api_key if api_key is not None
           else first_env((OPENALEX_KEY_ENV,))).strip()
    unique, seen = [], set()
    for raw in dois or ():
        cleaned = _clean_doi_value(raw)
        if not cleaned:
            continue
        folded = cleaned.casefold()
        if folded in seen:
            continue
        seen.add(folded)
        unique.append(cleaned)
    if not unique:
        return {}

    base = str(base_url or "https://api.openalex.org").rstrip("/")
    step = max(1, int(batch_size or BATCH_SIZE))
    cache: dict = {}
    for start in range(0, len(unique), step):
        if callable(should_stop) and should_stop():
            break
        chunk = unique[start:start + step]
        values = "|".join("https://doi.org/" + urllib.parse.quote(doi, safe="/")
                          for doi in chunk)
        url = "%s/works?filter=doi:%s&per-page=%d&select=%s" % (
            base, values, len(chunk), BATCH_SELECT)
        headers = {"Authorization": "Bearer " + key} if key else None
        payload = _get_json(transport, url, headers)
        if payload is None:
            # 优雅降级：返回已累积的部分缓存（首批失败时仍是 {}，与旧行为一致），
            # 绝不因为某一批失败就丢掉前面已经取到的预取结果。
            return cache
        for work in payload.get("results") or ():
            if not isinstance(work, dict):
                continue
            returned = _clean_doi_value(work.get("doi"))
            if not returned:
                continue
            folded = returned.casefold()
            if folded not in seen:
                continue      # 只收录本次请求集合里的精确 DOI（防错配）
            entry = cache.setdefault(folded, {"fast_candidates": [],
                                              "fallback_candidates": []})
            if include_content and key:
                has_content = work.get("has_content")
                has_pdf = (bool(has_content.get("pdf"))
                           if isinstance(has_content, dict) else False)
                content_urls = work.get("content_urls")
                pdf_url = ""
                if isinstance(content_urls, dict):
                    pdf_url = str(content_urls.get("pdf") or "").strip()
                if has_pdf and pdf_url.startswith(("http://", "https://")):
                    entry["fast_candidates"].append(
                        Candidate("openalex_content", sanitize_url(pdf_url),
                                  doi=returned, note=CONTENT_NOTE))
            if include_locations:
                entry["fallback_candidates"] = _locations_to_candidates(returned, work)
        if callable(on_chunk):
            try:
                on_chunk(min(start + len(chunk), len(unique)), len(unique))
            except Exception:  # noqa: BLE001 - 进度回调异常绝不中断预取
                pass
    return cache
