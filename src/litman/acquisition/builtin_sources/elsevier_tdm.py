"""Elsevier ScienceDirect 官方 TDM（``api.elsevier.com``）：机构订阅的合法全文。

与 Wiley 同构（前缀门控 + 零无效请求 + Token 绝不进 URL），但有两处 Elsevier
特有的硬性约束，写在最前面：

1. **``Accept`` 必须是 ``application/pdf``**。带上 ``,*/*`` 之类的通配，Elsevier
   会按默认协商返回 **XML 全文**（``Content-Type: application/xml``）——那是
   可读的 TDM 数据，但不是 PDF，落盘后校验必然失败。下载器对该域写死的
   ``Accept`` 就是为了这个。
2. **机构 Token 是 ``X-ELS-Insttoken``**，与 API Key（``X-ELS-APIKey``）分开传。
   很多学校合同只开 XML TDM 不开 PDF，这种情况下服务端会回 XML，由下载器按
   ``Content-Type`` 拦截成 ``HTML_NOT_PDF``（不写一个字节、空槽清理干净）。

3. **只有个人 Key 时的"单页预览陷阱"（V2.9.1 实网踩坑）**：个人 ``ELSEVIER_KEY``
   去取 ``10.1016/j.gep.2007.10.009`` 会返回 ``200 application/pdf``、24.1 MB，
   下载耗时 145s，打开却**只有第 1 页**（``pages=1`` 预览）。既烧流量又必然被
   校验拒收。所以本源的默认启用条件是：**有 Key 且（有 Insttoken 或显式
   ``ELSEVIER_PDF_OPT_IN=1``）**；否则整源禁用并返回
   ``SKIPPED_PREVIEW_RISK``（零网络请求）。
"""

from __future__ import annotations

import os
import urllib.parse

from ..sources import Candidate, SourceResult, sanitize_url

PLUGIN_MANIFEST = {
    "api_version": 1,
    "name": "elsevier_tdm",
    "display_name": "Elsevier ScienceDirect TDM",
    "version": "1.1",
    "description": "通过 Elsevier 官方 TDM 接口取机构订阅内的完整 PDF；需要 API Key"
                   "（ELSEVIER_API_KEY 或兼容的 ELSEVIER_KEY）。仅个人 Key 会返回"
                   "单页预览，因此还需机构 Insttoken 或显式 ELSEVIER_PDF_OPT_IN=1。",
    "required_env": ["ELSEVIER_API_KEY"],
    "optional_env": ["ELSEVIER_KEY", "ELSEVIER_INSTTOKEN", "ELSEVIER_INST_TOKEN",
                     "ELSEVIER_PDF_OPT_IN"],
    "homepage": "https://dev.elsevier.com/",
}

# 用户既有配置里普遍写 ``ELSEVIER_KEY``；官方文档写 ``ELSEVIER_API_KEY``。等价。
ELSEVIER_KEY_ENVS = ("ELSEVIER_API_KEY", "ELSEVIER_KEY")
# 机构 Token 的两种写法（``INSTTOKEN`` 在旧脚本里更常见）。
ELSEVIER_INSTTOKEN_ENVS = ("ELSEVIER_INSTTOKEN", "ELSEVIER_INST_TOKEN")
# 只持个人 Key 时，必须**显式**承认"可能只拿到单页预览"才放行。
ELSEVIER_OPT_IN_ENV = "ELSEVIER_PDF_OPT_IN"
_TRUTHY = {"1", "true", "yes", "on"}
ELSEVIER_DOI_PREFIXES = ("10.1016/", "10.1006/", "10.1053/", "10.1054/", "10.1067/",
                         "10.1078/")
TDM_NOTE = "elsevier_tdm_pdf"
ENDPOINT = "https://api.elsevier.com/content/article/doi/%s"


def _first_env(names, environ=None) -> str:
    env = os.environ if environ is None else environ
    for name in names:
        value = str(env.get(name) or "").strip()
        if value:
            return value
    return ""


def api_key(environ=None) -> str:
    return _first_env(ELSEVIER_KEY_ENVS, environ)


def insttoken(environ=None) -> str:
    return _first_env(ELSEVIER_INSTTOKEN_ENVS, environ)


def pdf_opt_in(environ=None) -> bool:
    """``ELSEVIER_PDF_OPT_IN`` 是否为真值（``1/true/yes/on``，大小写不敏感）。"""
    env = os.environ if environ is None else environ
    return str(env.get(ELSEVIER_OPT_IN_ENV) or "").strip().casefold() in _TRUTHY


def missing_required_env(environ=None) -> list:
    """按"真正能不能用"报缺口，而不是只看清单里的规范名。

    * 没有 Key → 缺 ``ELSEVIER_API_KEY``；
    * 有 Key 但既无 Insttoken 也未显式 opt-in → 缺 ``ELSEVIER_INSTTOKEN``
      （否则只配个人 Key 的机器会在 ``sources list`` 里显示"就绪"，实际只能
      拿到单页预览）。
    """
    if not api_key(environ):
        return ["ELSEVIER_API_KEY"]
    if not insttoken(environ) and not pdf_opt_in(environ):
        return ["ELSEVIER_INSTTOKEN"]
    return []


def article_url(doi: str) -> str:
    """官方 TDM 端点；DOI 里的 ``/`` 保持裸斜杠（Elsevier 要求路径两段）。"""
    return ENDPOINT % urllib.parse.quote(str(doi or "").strip(), safe="/")


class ElsevierTDMAdapter:
    """Elsevier TDM：前缀门控 + 直链产出，``fetch()`` 全程零网络。"""

    name = "elsevier_tdm"

    def __init__(self, transport, *, key: str | None = None,
                 inst_token: str | None = None, opt_in: bool | None = None,
                 doi_prefixes=None, enabled: bool = True) -> None:
        self.transport = transport
        self.key = str(key if key is not None else api_key()).strip()
        self.inst_token = str(inst_token if inst_token is not None
                              else insttoken()).strip()
        # 只持个人 Key 时默认不放行：Elsevier 会回 24 MB 的单页预览。
        self.opt_in = bool(pdf_opt_in() if opt_in is None else opt_in)
        prefixes = ELSEVIER_DOI_PREFIXES if doi_prefixes is None else doi_prefixes
        self.doi_prefixes = tuple(str(p).strip().casefold()
                                  for p in prefixes or () if str(p).strip())
        self.preview_risk = bool(self.key and not self.inst_token and not self.opt_in)
        self.enabled = bool(enabled and self.key and not self.preview_risk)

    def covers(self, doi: str) -> bool:
        folded = str(doi or "").strip().casefold()
        return bool(folded) and any(folded.startswith(p) for p in self.doi_prefixes)

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not self.key:
            return SourceResult(self.name, "SKIPPED_NO_KEY", [],
                                "未配置 Elsevier API Key，未发起请求", skipped=True)
        if self.preview_risk:
            # 24 MB / 145s 换一张首页预览：纯亏，直接不发起请求。
            return SourceResult(self.name, "SKIPPED_PREVIEW_RISK", [],
                                "仅配置个人 API Key（无 Insttoken / 未显式 "
                                "ELSEVIER_PDF_OPT_IN），Elsevier 只会返回单页预览",
                                skipped=True)
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        if not self.covers(doi):
            return SourceResult(self.name, "NO_OA_CANDIDATE", [],
                                "DOI 不在 Elsevier 订阅前缀内")
        return SourceResult(self.name, "CANDIDATES", [
            Candidate(self.name, sanitize_url(article_url(doi)), doi=doi, note=TDM_NOTE)])


def create_source(context):
    """标准工厂：Key / 机构 Token / opt-in 都只经清单白名单读取。"""
    return ElsevierTDMAdapter(
        context.transport,
        key=_first_ctx_env(context, ELSEVIER_KEY_ENVS),
        inst_token=_first_ctx_env(context, ELSEVIER_INSTTOKEN_ENVS),
        opt_in=str(context.env(ELSEVIER_OPT_IN_ENV) or "").strip().casefold() in _TRUTHY)


def _first_ctx_env(context, names) -> str:
    for name in names:
        value = str(context.env(name) or "").strip()
        if value:
            return value
    return ""
