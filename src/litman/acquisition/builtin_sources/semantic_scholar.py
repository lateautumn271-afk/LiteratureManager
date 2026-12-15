"""Semantic Scholar Graph：openAccessPdf + PMC/arXiv 外部 ID（可选 `DOFE_S2_KEY`）。"""

from __future__ import annotations

import urllib.parse

from ...env_lookup import first_env
from ..sources import (
    Candidate,
    SourceResult,
    _JsonSourceAdapter,
    _normalize_one,
    arxiv_pdf_url,
    normalize_pmcid,
    pmc_pdf_url,
    pmc_s3_pdf_url,
    sanitize_url,
)

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "semantic_scholar",
    "display_name": "Semantic Scholar",
    "version": "1.0",
    "description": "Semantic Scholar Graph API：开放获取 PDF、PMC 与 arXiv 标识；可选 Key 只走 x-api-key 头。",
    "required_env": [],
    "optional_env": ["DOFE_S2_KEY"],
    "homepage": "https://www.semanticscholar.org",
}


S2_KEY_ENV = "DOFE_S2_KEY"


class SemanticScholarOAAdapter(_JsonSourceAdapter):
    """Semantic Scholar Graph API：openAccessPdf + PMC/arXiv 外部 ID。

    可选 ``DOFE_S2_KEY`` 只走请求头 ``x-api-key``：绝不入 URL、绝不入日志。
    """

    name = "semantic_scholar"
    default_base = "https://api.semanticscholar.org/graph/v1"

    def __init__(self, transport, *, base_url: str | None = None,
                 api_key: str | None = None, enabled: bool = True) -> None:
        self.api_key = str(api_key if api_key is not None
                           else first_env((S2_KEY_ENV,))).strip()
        super().__init__(transport, base_url=base_url, enabled=enabled)

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        url = "%s/paper/DOI:%s?fields=openAccessPdf,externalIds" % (
            self.base_url, urllib.parse.quote(doi, safe="/"))
        headers = {"x-api-key": self.api_key} if self.api_key else {}
        payload, error, status = self._get_json(url, headers=headers)
        if error:
            return SourceResult(self.name, error, [], "Semantic Scholar 请求失败",
                                http_status=status)

        record = payload or {}
        rows = []
        open_pdf = record.get("openAccessPdf") or {}
        if isinstance(open_pdf, dict):
            link = str(open_pdf.get("url") or "").strip()
            if link:
                direct, note = _normalize_one(link)
                rows.append(Candidate(self.name, sanitize_url(direct), doi=doi,
                                      note=note or "oa_pdf"))
        external = record.get("externalIds") or {}
        if isinstance(external, dict):
            pmcid = normalize_pmcid(external.get("PubMedCentral"))
            if pmcid:
                # AWS 公开桶优先：匿名 HTTPS 对象存储，不经过任何反爬校验。
                rows.append(Candidate(self.name, pmc_s3_pdf_url(pmcid), doi=doi,
                                      note="pmc_pdf"))
                rows.append(Candidate(self.name, pmc_pdf_url(pmcid), doi=doi,
                                      note="pmc_pdf"))
            arxiv_id = str(external.get("ArXiv") or "").strip()
            if arxiv_id:
                rows.append(Candidate(self.name, arxiv_pdf_url(arxiv_id), doi=doi,
                                      note="arxiv_pdf"))
        if not rows:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "无开放获取 PDF")
        return SourceResult(self.name, "CANDIDATES", rows)


def create_source(context):
    return SemanticScholarOAAdapter(context.transport,
                                    api_key=context.env("DOFE_S2_KEY"))
