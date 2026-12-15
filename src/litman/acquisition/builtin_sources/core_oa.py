"""CORE API v3：优先高校机构库直链（需 `CORE_API_KEY`，只走 Bearer 头）。"""

from __future__ import annotations

import urllib.parse

from ...env_lookup import first_env
from ..sources import (
    Candidate,
    SourceResult,
    _JsonSourceAdapter,
    _host_is,
    _iter_strings,
    _normalize_one,
    _url_host,
    sanitize_url,
)

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "core",
    "display_name": "CORE",
    "version": "1.0",
    "description": "CORE API v3：开放获取聚合，优先返回高校机构库直链；需要 CORE_API_KEY。",
    "required_env": ["CORE_API_KEY"],
    "optional_env": [],
    "homepage": "https://core.ac.uk",
}


CORE_KEY_ENV = "CORE_API_KEY"


class CoreOAAdapter(_JsonSourceAdapter):
    """CORE API v3：优先拿高校机构库直链（绕开出版商 Cloudflare）。

    Key 只走 ``Authorization: Bearer`` 头；未配置时整源禁用，零请求。
    """

    name = "core"
    default_base = "https://api.core.ac.uk/v3"

    def __init__(self, transport, *, base_url: str | None = None,
                 api_key: str | None = None, enabled: bool = True) -> None:
        self.api_key = str(api_key if api_key is not None
                           else first_env((CORE_KEY_ENV,))).strip()
        super().__init__(transport, base_url=base_url,
                         enabled=bool(enabled and self.api_key))

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not self.api_key:
            return SourceResult(self.name, "SKIPPED_NO_KEY", [],
                                "未配置 CORE_API_KEY，未发起请求", skipped=True)
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        url = "%s/search/works?q=%s&limit=5" % (
            self.base_url, urllib.parse.quote('doi:"%s"' % doi, safe=""))
        payload, error, status = self._get_json(
            url, headers={"Authorization": "Bearer " + self.api_key})
        if error:
            return SourceResult(self.name, error, [], "CORE 请求失败", http_status=status)

        rows, seen, matched = [], set(), False
        for record in (payload or {}).get("results") or []:
            if not isinstance(record, dict):
                continue
            record_doi = str(record.get("doi") or "").strip()
            if record_doi and record_doi.casefold() != doi.casefold():
                continue
            matched = matched or bool(record_doi)
            # 机构库直链优先：core.ac.uk 自身域名也常被 Cloudflare 拦。
            institutional, own = [], []
            for link in _iter_strings(record.get("sourceFulltextUrls")):
                link = str(link or "").strip()
                if not link.startswith(("http://", "https://")):
                    continue
                (own if _host_is(_url_host(link), "core.ac.uk") else institutional).append(link)
            download = str(record.get("downloadUrl") or "").strip()
            if download.startswith(("http://", "https://")):
                own.append(download)
            for link in institutional + own:
                direct, note = _normalize_one(link)
                key = direct.casefold()
                if key in seen:
                    continue
                seen.add(key)
                rows.append(Candidate(self.name, sanitize_url(direct), doi=doi,
                                      note=note or "repo_pdf"))
        if not rows:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "CORE 无可用全文直链")
        return SourceResult(self.name, "CANDIDATES", rows)


def create_source(context):
    return CoreOAAdapter(context.transport, api_key=context.env("CORE_API_KEY"))
