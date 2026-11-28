"""OpenAIRE Graph v2：免 Key 的机构库镜像来源（COAR 访问权编码）。"""

from __future__ import annotations

import urllib.parse

from ..sources import (
    Candidate,
    SourceResult,
    _JsonSourceAdapter,
    _is_open_access,
    _iter_strings,
    _looks_like_pdf_link,
    _normalize_one,
    _pid_values,
    sanitize_url,
)

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "openaire",
    "display_name": "OpenAIRE",
    "version": "1.0",
    "description": "OpenAIRE Graph v2：免 Key 的开放获取聚合，机构库镜像的主力来源。",
    "required_env": [],
    "optional_env": [],
    "homepage": "https://graph.openaire.eu",
}


class OpenAireOAAdapter(_JsonSourceAdapter):
    """OpenAIRE Graph v2：免费免 Key，机构库镜像的主要来源之一。"""

    name = "openaire"
    default_base = "https://api.openaire.eu/graph/v2"

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        url = "%s/researchProducts?pid=%s" % (self.base_url,
                                              urllib.parse.quote(doi, safe=""))
        payload, error, status = self._get_json(url)
        if error:
            return SourceResult(self.name, error, [], "OpenAIRE 请求失败",
                                http_status=status)

        results = (payload or {}).get("results") or []
        rows, matched, mismatched = [], False, False
        for record in results:
            if not isinstance(record, dict):
                continue
            found = _pid_values(record)
            if found and not any(value.casefold() == doi.casefold() for value in found):
                mismatched = True
                continue
            matched = matched or bool(found)
            for instance in record.get("instances") or []:
                if not isinstance(instance, dict):
                    continue
                if not _is_open_access(instance):
                    continue
                for link in _iter_strings([instance.get("urls"), instance.get("url"),
                                           instance.get("downloadUrl")]):
                    link = str(link or "").strip()
                    if not link.startswith(("http://", "https://")):
                        continue
                    direct, note = _normalize_one(link)
                    # 要么本身就是 PDF 形状，要么能被归一化成已知直链（PMC/HAL/arXiv/BMC）。
                    if not (_looks_like_pdf_link(link) or direct != link):
                        continue
                    rows.append(Candidate(self.name, sanitize_url(direct), doi=doi,
                                          note=note or "repo_pdf"))
        if not rows:
            code = "DOI_MISMATCH" if mismatched and not matched else "NO_OA_CANDIDATE"
            detail = ("返回记录 DOI 与查询不一致，未采信" if code == "DOI_MISMATCH"
                      else "OpenAIRE 无可用开放获取 PDF")
            return SourceResult(self.name, code, [], detail)
        return SourceResult(self.name, "CANDIDATES", rows)


def create_source(context):
    return OpenAireOAAdapter(context.transport)
