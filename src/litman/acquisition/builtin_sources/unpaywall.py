"""Unpaywall：只取 `url_for_pdf`；未配置邮箱时整源禁用（绝不伪造默认邮箱）。"""

from __future__ import annotations

import os
import urllib.parse

from ..sources import (
    Candidate,
    SourceResult,
    _JsonSourceAdapter,
    _normalize_one,
    is_open_repository_url,
    sanitize_url,
)

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "unpaywall",
    "display_name": "Unpaywall",
    "version": "1.0",
    "description": "Unpaywall：按 DOI 查询合法开放获取 PDF 直链；需要联系邮箱，未配置则整源禁用。",
    "required_env": ["UNPAYWALL_EMAIL"],
    "optional_env": ["LM_UNPAYWALL_EMAIL"],
    "homepage": "https://unpaywall.org",
}


UNPAYWALL_EMAIL_ENV = ("UNPAYWALL_EMAIL", "LM_UNPAYWALL_EMAIL")


def unpaywall_email_from_env() -> str:
    for name in UNPAYWALL_EMAIL_ENV:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


class UnpaywallSourceAdapter(_JsonSourceAdapter):
    """Unpaywall：只取 ``url_for_pdf``，未配置邮箱时保持禁用（绝不伪造默认邮箱）。"""

    name = "unpaywall"
    default_base = "https://api.unpaywall.org/v2"

    def __init__(self, transport, *, base_url: str | None = None,
                 email: str | None = None, enabled: bool = True) -> None:
        self.email = str(email if email is not None else unpaywall_email_from_env()).strip()
        super().__init__(transport, base_url=base_url, enabled=bool(enabled and self.email))

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not self.email:
            return SourceResult(self.name, "SKIPPED_NO_EMAIL", [],
                                "未配置 UNPAYWALL_EMAIL，未发起请求", skipped=True)
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        url = "%s/%s?email=%s" % (self.base_url,
                                  urllib.parse.quote(doi, safe=""),
                                  urllib.parse.quote(self.email, safe="@"))
        payload, error, status = self._get_json(url)
        if error:
            return SourceResult(self.name, error, [], "Unpaywall 请求失败", http_status=status)

        record = payload or {}
        returned = str(record.get("doi") or "").strip()
        if returned and returned.casefold() != doi.casefold():
            return SourceResult(self.name, "DOI_MISMATCH", [], "返回 DOI 与查询不一致")
        if record.get("is_oa") is False and not record.get("oa_locations"):
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "Unpaywall 标记为闭源")

        rows, seen = [], set()
        locations = [record.get("best_oa_location")] + list(record.get("oa_locations") or [])
        for location in locations:
            if not isinstance(location, dict):
                continue
            pdf_url = str(location.get("url_for_pdf") or "").strip()
            if not pdf_url:
                # 开放仓储常常只登记落地页（ZORA / SONAR / HAL / 机构库）。
                # 只认已知开放仓储，绝不对出版商付费墙做展开尝试。
                landing = str(location.get("url_for_landing_page") or "").strip()
                if landing and is_open_repository_url(landing):
                    pdf_url = landing
            if not pdf_url:
                continue  # 纯 HTML 落地页不当 PDF 用
            direct, note = _normalize_one(pdf_url)
            if direct.casefold() in seen:
                continue
            seen.add(direct.casefold())
            rows.append(Candidate(self.name, sanitize_url(direct), doi=doi,
                                  note=note or "oa_pdf"))
        if not rows:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "无 url_for_pdf 直链")
        return SourceResult(self.name, "CANDIDATES", rows)


def create_source(context):
    email = (context.env("UNPAYWALL_EMAIL")
             or context.env("LM_UNPAYWALL_EMAIL") or "")
    return UnpaywallSourceAdapter(context.transport, email=email)
