"""校园网直连（Springer / Nature）：合法订阅直链，**全程零网络**。

为什么需要它
------------
本机校园网实测：``link.springer.com/content/pdf/10.1007/s00442-008-1015-0.pdf``
在携带重定向同域 Cookie 时直接返回 ``HTTP 200 application/pdf``——零 Cloudflare、
零人机验证；不带 Cookie 才会被重定向到 ``?error=cookies_not_supported``。
``www.nature.com`` 的 ``/articles/<suffix>.pdf`` 同属订阅直链。

因此本模块只做**确定性 URL 构造**，一个请求都不发：能不能下到由 ``StreamDownloader``
的真实 GET 决定（未订阅的刊物会返回 ``200 text/html``，被 0 字节 PDF 签名拦截为
``HTML_NOT_PDF``，干净落入 Stage-3 人工处理）。

合规边界（不可放宽）
--------------------
* 绝不做任何反爬/人机验证的自动绕过或自动等待；
* 绝不把 ACS / Wiley / Elsevier / Science / PNAS / T&F / AIP / RSC 等带 Cloudflare
  人机验证的站点放进本模块——那些只能由用户在可见 Chrome 里自己完成验证；
* 只构造 URL，不附加任何凭证、不读 Cookie、不碰 ``scihub``。
"""

from __future__ import annotations

import urllib.parse

from ..sources import Candidate, SourceResult, sanitize_url

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "campus_direct",
    "display_name": "校园网直连 (Springer/Nature)",
    "version": "1.0",
    "description": ("校园网订阅的 Springer/Nature 文献直链（零网络、仅按 DOI 前缀构造 URL）；"
                    "未订阅时返回 HTML 页面，由下载器识别为非 PDF。"),
    "required_env": [],
    "optional_env": [],
    "homepage": "",
}

# Springer / Pleiades / BMC / Palgrave / 俄语译刊：同一个 link.springer.com 内容端点。
SPRINGER_PREFIXES = ("10.1007/", "10.1023/", "10.1186/", "10.1057/", "10.1134/")
SPRINGER_PDF_TEMPLATE = "https://link.springer.com/content/pdf/%s.pdf"
# Nature 只认形如 10.1038/s41586-020-1234-5 的单段后缀（带斜杠的是系列刊，走别的路）。
NATURE_PREFIX = "10.1038/"
NATURE_PDF_TEMPLATE = "https://www.nature.com/articles/%s.pdf"


def springer_pdf_url(doi: str) -> str:
    """Springer 内容端点直链；DOI 保留 ``/`` 与 ``:``，其余按 URL 规则转义。"""
    value = str(doi or "").strip()
    if not value:
        return ""
    return SPRINGER_PDF_TEMPLATE % urllib.parse.quote(value, safe="/:")


def nature_pdf_url(doi: str) -> str:
    """Nature 单篇 PDF 直链；后缀必须非空且不含 ``/``（否则是系列刊，不认识就别猜）。"""
    value = str(doi or "").strip()
    if not value.casefold().startswith(NATURE_PREFIX.casefold()):
        return ""
    suffix = value[len(NATURE_PREFIX):].strip("/")
    if not suffix or "/" in suffix:
        return ""
    return NATURE_PDF_TEMPLATE % urllib.parse.quote(suffix, safe="-.")


def direct_pdf_url(doi: str) -> tuple[str, str]:
    """按 DOI 前缀给出 ``(url, note)``；不认识的前缀返回 ``("", "")``。"""
    lowered = str(doi or "").strip().casefold()
    if not lowered:
        return "", ""
    if any(lowered.startswith(prefix) for prefix in SPRINGER_PREFIXES):
        return springer_pdf_url(doi), "campus_pdf"
    if lowered.startswith(NATURE_PREFIX.casefold()):
        url = nature_pdf_url(doi)
        # 系列刊（后缀带 ``/``）构造不出直链：返回空 note，绝不留下"有 note 无 URL"
        # 的半成品候选，否则上游会把空串当成一条候选。
        return (url, "campus_pdf") if url else ("", "")
    return "", ""


class CampusDirectAdapter:
    """零网络适配器：只把 DOI 翻译成订阅直链，绝不发请求。"""

    name = "campus_direct"

    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = bool(enabled)

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        url, note = direct_pdf_url(doi)
        if not url:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [],
                                "DOI 前缀不属于校园网直连范围（仅 Springer / Nature）")
        safe = sanitize_url(url)
        if not safe:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "构造出的直链未通过安全校验")
        return SourceResult(self.name, "CANDIDATES",
                            [Candidate(self.name, safe, doi=doi, note=note)],
                            "校园网直链（未订阅时为 HTML）")


def create_source(context):
    return CampusDirectAdapter(enabled=True)
