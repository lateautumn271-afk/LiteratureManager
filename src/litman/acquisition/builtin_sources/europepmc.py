"""Europe PMC：PMC 全文与开放获取 PDF 直链（官方 REST，免 Key）。"""

from __future__ import annotations

import urllib.parse

from ..sources import (
    Candidate,
    SourceResult,
    _JsonSourceAdapter,
    normalize_pmcid,
    pmc_pdf_url,
    pmc_s3_pdf_url,
    sanitize_url,
)

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "europepmc",
    "display_name": "Europe PMC",
    "version": "1.0",
    "description": "Europe PMC 官方 REST：PMC 编号转公开 PDF 渲染直链，并保留 BMC 备用直链。",
    "required_env": [],
    "optional_env": [],
    "homepage": "https://europepmc.org",
}


class EuropePMCSourceAdapter(_JsonSourceAdapter):
    """Europe PMC 官方 REST：PMC 编号 → 公开 PDF 渲染直链。"""

    name = "europepmc"
    default_base = "https://www.ebi.ac.uk/europepmc/webservices/rest"

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        query = 'DOI:"%s"' % doi.replace('"', "")
        url = "%s/search?%s" % (self.base_url, urllib.parse.urlencode(
            {"query": query, "format": "json", "resultType": "core", "pageSize": 5}))
        payload, error, status = self._get_json(url)
        if error:
            return SourceResult(self.name, error, [], "Europe PMC 请求失败",
                                http_status=status)

        entries = ((payload or {}).get("resultList") or {}).get("result") or []
        rows, matched, mismatched = [], False, False
        for entry in entries:
            entry_doi = str(entry.get("doi") or "").strip()
            # DOI 必须大小写无关地逐字一致，否则宁可不给候选（错配比缺文更糟）。
            if entry_doi.casefold() != doi.casefold():
                mismatched = mismatched or bool(entry_doi)
                continue
            matched = True
            pmcid = normalize_pmcid(entry.get("pmcid"))
            if pmcid:
                # AWS 公开桶优先：匿名 HTTPS 对象存储，不经过任何反爬校验。
                rows.append(Candidate(self.name, pmc_s3_pdf_url(pmcid), doi=doi,
                                      note="pmc_pdf"))
                rows.append(Candidate(self.name, pmc_pdf_url(pmcid), doi=doi,
                                      note="pmc_pdf"))
            for item in ((entry.get("fullTextUrlList") or {}).get("fullTextUrl") or []):
                if str(item.get("documentStyle") or "").casefold() != "pdf":
                    continue
                availability = str(item.get("availability") or "").casefold()
                code = str(item.get("availabilityCode") or "").upper()
                if code not in {"OA", "F", "O"} and "open" not in availability \
                        and "free" not in availability:
                    continue
                link = str(item.get("url") or "").strip()
                if link:
                    rows.append(Candidate(self.name, sanitize_url(link), doi=doi, note="oa_pdf"))

        if not rows:
            code = "DOI_MISMATCH" if mismatched and not matched else "NO_OA_CANDIDATE"
            detail = ("返回条目 DOI 与查询不一致，未采信" if code == "DOI_MISMATCH"
                      else "Europe PMC 无开放获取全文")
            return SourceResult(self.name, code, [], detail)
        work_id = None
        if matched and entries:
            work_id = str(entries[0].get("id") or "").strip() or None
        return SourceResult(self.name, "CANDIDATES", rows, work_id=work_id)


def create_source(context):
    """按模块标准装配适配器（内置源同样走工厂，便于统一停用/替换）。"""
    return EuropePMCSourceAdapter(context.transport)
