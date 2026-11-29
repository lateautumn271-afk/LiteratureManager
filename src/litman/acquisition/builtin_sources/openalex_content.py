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

import os
import urllib.parse

from ..sources import (
    Candidate,
    SourceResult,
    _JsonSourceAdapter,
    _clean_doi_value,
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
                           else (os.environ.get(OPENALEX_KEY_ENV) or "")).strip()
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
