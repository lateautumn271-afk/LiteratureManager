"""BHL API v3：生物多样性遗产图书馆的公开扫描 PDF（需 `BHL_API_KEY`）。"""

from __future__ import annotations

import urllib.parse

from ...env_lookup import first_env
from ..sources import (
    EMPTY_RESPONSE,
    Candidate,
    SourceResult,
    _JsonSourceAdapter,
    _iter_strings,
    _normalize_one,
    sanitize_url,
)

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "bhl",
    "display_name": "BHL（Biodiversity Heritage Library）",
    "version": "1.0",
    "description": "BHL API v3：按 DOI 查找公开扫描 PDF；需要 BHL_API_KEY，产出 URL 会剥离 apikey。",
    "required_env": ["BHL_API_KEY"],
    "optional_env": [],
    "homepage": "https://www.biodiversitylibrary.org",
}


BHL_KEY_ENV = "BHL_API_KEY"


class BhlOAAdapter(_JsonSourceAdapter):
    """BHL API v3：生物多样性遗产图书馆的公开扫描 PDF。

    BHL 要求 ``apikey`` 作为查询参数（这是它的接口约定），因此产出 URL 必须
    先经 :func:`sanitize_url` 剥离 `apikey` 再进候选。
    """

    name = "bhl"
    default_base = "https://www.biodiversitylibrary.org/api3"

    def __init__(self, transport, *, base_url: str | None = None,
                 api_key: str | None = None, enabled: bool = True) -> None:
        self.api_key = str(api_key if api_key is not None
                           else first_env((BHL_KEY_ENV,))).strip()
        super().__init__(transport, base_url=base_url,
                         enabled=bool(enabled and self.api_key))

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not self.api_key:
            return SourceResult(self.name, "SKIPPED_NO_KEY", [],
                                "未配置 BHL_API_KEY，未发起请求", skipped=True)
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        url = "%s?%s" % (self.base_url, urllib.parse.urlencode({
            "op": "GetPartByIdentifier", "type": "doi", "value": doi,
            "format": "json", "apikey": self.api_key}))
        payload, error, status = self._get_json(url)
        if error == EMPTY_RESPONSE:
            # BHL 对"查无此 DOI"的官方答复就是 200 + 空正文（Content-Type 仍是
            # application/json）。这既不是传输故障也不是坏响应，只是一条**没有
            # 记录**；报成 INVALID_RESPONSE 会让整批条目看起来像接口挂了。
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "BHL 无匹配记录",
                                http_status=status)
        if error:
            return SourceResult(self.name, error, [], "BHL 请求失败", http_status=status)

        rows = []
        for link in _iter_strings(payload):
            link = str(link or "").strip()
            if not link.startswith(("http://", "https://")):
                continue
            path = urllib.parse.urlsplit(link).path.casefold()
            if not path.endswith(".pdf"):
                continue  # 只采信明确的 PDF 直链
            direct, note = _normalize_one(link)
            rows.append(Candidate(self.name, sanitize_url(direct), doi=doi,
                                  note=note or "oa_pdf"))
        if not rows:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "BHL 无 PDF 直链")
        return SourceResult(self.name, "CANDIDATES", rows)


def create_source(context):
    return BhlOAAdapter(context.transport, api_key=context.env("BHL_API_KEY"))
