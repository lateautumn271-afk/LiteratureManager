"""Wiley 官方 TDM API（``api.wiley.com``）：机构订阅的合法全文直链。

为什么单独一个源：Wiley 的 TDM 端点是**一次 GET 就返回 PDF 字节**的官方接口，
既不是开放仓储、也不是网页落地页。它需要机构级 Token，且配额按请求计，所以本
模块把自己做成「零无效请求」的形态：

* 没有 Token → ``enabled=False``，``fetch()`` 直接 ``SKIPPED_NO_KEY``，不联网；
* DOI 前缀不命中 → 直接 ``NO_OA_CANDIDATE``，同样不联网；
* 命中 → 只产出一条干净候选 URL，**Token 绝不进 URL**（由下载器按域名附加
  ``Wiley-TDM-Client-Token`` 请求头）。

端点形如::

    https://api.wiley.com/onlinelibrary/tdm/v1/articles/10.1002%2Fadvs.202001234

注意 ``/`` 必须编码成 ``%2F``：官方 TDM 服务把 DOI 当作**单个路径段**解析，保留
裸斜杠会被路由成 ``10.1002/advs.202001234`` 两级路径而 404。
"""

from __future__ import annotations

import os
import urllib.parse

from ..sources import Candidate, SourceResult, sanitize_url

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "wiley_tdm",
    "display_name": "Wiley TDM API",
    "version": "1.0",
    "description": "通过 Wiley 官方 TDM 接口取机构订阅内的 PDF；"
                   "需要机构 TDM Token（只走请求头，绝不进 URL）。",
    "required_env": ["WILEY_TDM_TOKEN"],
    "optional_env": ["WILEY_TDM_CLIENT_TOKEN", "TDM_API_TOKEN"],
    "homepage": "https://onlinelibrary.wiley.com/library-info/resources/text-and-datamining",
}

# 官方 ``wiley-tdm`` 包认 ``TDM_API_TOKEN``，自建脚本习惯 ``WILEY_TDM_TOKEN`` /
# ``WILEY_TDM_CLIENT_TOKEN``。三者等价，按此优先级取第一个非空值。
WILEY_TDM_TOKEN_ENVS = ("WILEY_TDM_TOKEN", "WILEY_TDM_CLIENT_TOKEN", "TDM_API_TOKEN")
# 只对这些 DOI 前缀发请求：省配额，也避免把非 Wiley 文献送去 Wiley 的接口。
WILEY_DOI_PREFIXES = ("10.1002/", "10.1111/", "10.1029/", "10.1034/", "10.1046/",
                      "10.1096/", "10.1113/", "10.1155/", "10.15252/")
TDM_NOTE = "wiley_tdm_pdf"
ENDPOINT = "https://api.wiley.com/onlinelibrary/tdm/v1/articles/%s"


def _first_env(names, environ=None) -> str:
    env = os.environ if environ is None else environ
    for name in names:
        value = str(env.get(name) or "").strip()
        if value:
            return value
    return ""


def tdm_token(environ=None) -> str:
    """按优先级取第一个非空的 Token（别名顺序即官方兼容顺序）。"""
    return _first_env(WILEY_TDM_TOKEN_ENVS, environ)


def missing_required_env(environ=None) -> list:
    """任一别名有值就不算缺；三个都空才报 ``WILEY_TDM_TOKEN``。

    ``source_registry`` 用它算 ``missing_env``：用户配的是 ``TDM_API_TOKEN`` 时，
    清单里声明的 ``WILEY_TDM_TOKEN`` 本身是空的，不能据此把源判成"未就绪"。
    """
    return [] if tdm_token(environ) else ["WILEY_TDM_TOKEN"]


def article_url(doi: str) -> str:
    """官方 TDM 端点；DOI 整体作为单一路径段（``/`` → ``%2F``）。"""
    return ENDPOINT % urllib.parse.quote(str(doi or "").strip(), safe="")


class WileyTDMAdapter:
    """Wiley TDM：前缀门控 + 直链产出，``fetch()`` 全程零网络。"""

    name = "wiley_tdm"

    def __init__(self, transport, *, token: str | None = None,
                 doi_prefixes=None, enabled: bool = True) -> None:
        self.transport = transport
        self.token = str(token if token is not None else tdm_token()).strip()
        prefixes = WILEY_DOI_PREFIXES if doi_prefixes is None else doi_prefixes
        self.doi_prefixes = tuple(str(p).strip().casefold()
                                  for p in prefixes or () if str(p).strip())
        # 没 Token 就别进链：整源禁用，fetch() 也不会发请求。
        self.enabled = bool(enabled and self.token)

    def covers(self, doi: str) -> bool:
        """DOI 是否落在本单位订阅的 Wiley 前缀内（大小写不敏感）。"""
        folded = str(doi or "").strip().casefold()
        return bool(folded) and any(folded.startswith(p) for p in self.doi_prefixes)

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not self.token:
            return SourceResult(self.name, "SKIPPED_NO_KEY", [],
                                "未配置 Wiley TDM Token，未发起请求", skipped=True)
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        if not self.covers(doi):
            return SourceResult(self.name, "NO_OA_CANDIDATE", [],
                                "DOI 不在 Wiley 订阅前缀内")
        # URL 只含 DOI，不含任何凭证；Token 由下载器按域名附加请求头。
        return SourceResult(self.name, "CANDIDATES", [
            Candidate(self.name, sanitize_url(article_url(doi)), doi=doi, note=TDM_NOTE)])


def create_source(context):
    """标准工厂：Token 只经清单白名单读取（未配置时传空串 → 整源禁用）。"""
    return WileyTDMAdapter(context.transport, token=tdm_token_of(context))


def tdm_token_of(context) -> str:
    """走 ``SourceContext.env`` 的别名解析（只有清单声明过的变量才读得到）。"""
    for name in WILEY_TDM_TOKEN_ENVS:
        value = str(context.env(name) or "").strip()
        if value:
            return value
    return ""
