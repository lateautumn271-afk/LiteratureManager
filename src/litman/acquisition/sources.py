"""Source adapters, ordering, rate limiting and URL sanitisation (§6.2 / §6.6).

Default order is a *preference*, not an authorisation. A source that is not
explicitly enabled is reported as skipped and never contacted.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from ..portable import LAST_RESORT_SOURCES, PortableConfig, normalize_proxy_url
from ..keepalive import KeepAliveError, KeepAlivePool
from . import oa_discovery
from .source_health import SourceHealthTracker


def _cooldown_detail(seconds: float) -> str:
    """``COOLDOWN_SKIPPED`` 的人话说明（写进 ``source_attempts`` 与 trail）。"""
    return "源处于冷却期，剩余 %.0f 秒，本次不发请求" % max(0.0, float(seconds or 0.0))


# ``email`` 与 ``mailto`` 并列：Unpaywall 的礼貌邮箱是个人身份信息，绝不能出现在
# Candidate.url / 日志 / source_attempts 里。
SENSITIVE_PARAMS = ("api_key", "apikey", "token", "key", "auth", "signature", "mailto",
                    "email", "e-mail", "access_token", "password", "secret",
                    # V2.9：机构 TDM 的凭证参数名（它们只该出现在请求头里）
                    "insttoken", "x-els-apikey", "x-els-insttoken",
                    "wiley-tdm-client-token")
REDACTED = "REDACTED"
RETRYABLE_CODES = {"RATE_LIMITED", "SERVICE_UNAVAILABLE", "TIMEOUT", "TRANSPORT_ERROR"}
#: ``HTTP 200`` + 空响应体：不是"坏 JSON"，而是"这次确实没有内容"。BHL API v3
#: 查无此 DOI 时回的就是这个形态，必须与真的坏响应（``INVALID_RESPONSE``）分开。
EMPTY_RESPONSE = "EMPTY_RESPONSE"
USER_AGENT = "LiteratureManager/1.0 (+offline-first; no credential storage)"


def _normalize_proxy(value):
    """共享的代理地址规则（同 config：只认 http(s)、拒明文凭证）。

    空值 = 跟随系统代理/Mihomo TUN；这里不做任何全局设置变更。
    """
    return normalize_proxy_url(value)


def sanitize_url(url: str) -> str:
    """Strip credential-bearing query params before anything is logged or stored."""
    if not isinstance(url, str) or not url:
        return ""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return REDACTED
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    # Sensitive parameters are dropped entirely: keeping "api_key=REDACTED" would
    # still leak the parameter name into logs and violate the schema CHECK.
    cleaned = [(k, v) for k, v in query if k.lower() not in SENSITIVE_PARAMS]
    safe = parts._replace(query=urllib.parse.urlencode(cleaned), fragment="").geturl()
    # Defensive: an unparsable userinfo section must never leak.
    return re.sub(r"//[^/@]+@", "//", safe)


def referer_origin(url: str) -> str:
    """``scheme://host[:port]/``——只给 L2 镜像当 ``Referer`` 用的源站根地址。

    三条拒绝，任一命中就返回空串（由调用方回退到同源 Referer）：

    * 非 ``http(s)``：``Referer`` 只对网页来源域有意义；
    * 没有主机名：拼不出合法的源；
    * 带用户名/口令：明文凭证既不该进请求头，也不该进任何日志。

    只保留 scheme + host + port，路径/查询/片段一律丢掉：``Referer`` 只需要
    证明"请求来自哪个站"，带上落地页的查询串只会把 DOI 之外的参数外发出去。
    """
    text = str(url or "").strip()
    if not text:
        return ""
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port
    except ValueError:
        return ""
    scheme = parts.scheme.casefold()
    if scheme not in ("http", "https"):
        return ""
    host = parts.hostname or ""
    if not host:
        return ""
    if parts.username or parts.password:
        return ""
    if ":" in host and not host.startswith("["):    # IPv6 字面量必须带回方括号
        host = "[%s]" % host
    return "%s://%s%s/" % (scheme, host, ":%d" % port if port else "")


def sanitize_mapping(data: dict) -> dict:
    """Recursively redact sensitive keys before persisting candidate JSON."""
    def walk(value):
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()
                    if str(k).lower() not in SENSITIVE_PARAMS}
        if isinstance(value, list):
            return [walk(v) for v in value]
        if isinstance(value, str):
            return sanitize_url(value) if value.startswith(("http://", "https://")) else value
        return value
    return walk(data)


@dataclass
class Candidate:
    source: str
    url: str
    doi: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    size_bytes: int | None = None
    note: str = ""
    #: L2 镜像候选的**来源站**根地址，用作下载时的 ``Referer``。
    #:
    #: 实测 ``sci-hub.vg`` 把 PDF 放在另一个主机（``sci.bban.top``）上，那个主机
    #: 由 Cloudflare 守着：Referer 同源或缺失一律 403，只有 Referer 指向镜像
    #: 落地页那个域才放行。所以"来源站"必须跟着候选一起传下去——下载器只看
    #: 目标 URL 是算不出这个域的。默认 ``None``：所有既有位置/关键字构造与
    #: ``as_safe_dict()`` 的输出都逐字节不变。
    referer: str | None = None

    def as_safe_dict(self) -> dict:
        payload = {
            "source": self.source, "url": self.url, "doi": self.doi,
            "etag": self.etag, "last_modified": self.last_modified,
            "size_bytes": self.size_bytes, "note": self.note,
        }
        # 纯增量：只有真的带了来源站才多一个键，旧候选的字典形状一字不改。
        if self.referer:
            payload["referer"] = self.referer
        return sanitize_mapping(payload)


@dataclass
class SourceResult:
    source: str
    code: str
    candidates: list = field(default_factory=list)
    detail: str = ""
    skipped: bool = False
    http_status: int | None = None
    work_id: str | None = None
    title: str | None = None
    year: int | None = None

    @property
    def ok(self) -> bool:
        return self.code == "CANDIDATES" and bool(self.candidates)


class HttpTransport:
    """Minimal urllib transport; tests point it at 127.0.0.1 only."""

    mode = "HTTP"

    def __init__(self, *, timeout: float = 12.0, proxy_url: str | None = None) -> None:
        self.timeout = timeout
        # 代理只用本进程的 opener 装配：不动系统代理、不关 TLS 校验。
        self.proxy_url = _normalize_proxy(proxy_url)
        self._opener = None
        if self.proxy_url:
            handler = urllib.request.ProxyHandler({"http": self.proxy_url,
                                                   "https": self.proxy_url})
            self._opener = urllib.request.build_opener(handler)
        # 冷 TLS 握手实测 8–9 秒，Keep-Alive 复用同一连接只要 0.4–1.2 秒。
        # 只给 JSON API 用；PDF 流仍走 open_stream（那里要流式落盘）。
        self._keepalive = KeepAlivePool(proxy_url=self.proxy_url)

    def _send(self, request, timeout):
        if self._opener is not None:
            return self._opener.open(request, timeout=timeout)
        return urllib.request.urlopen(request, timeout=timeout)

    def open_stream(self, url: str, headers: dict | None = None):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity", **(headers or {})})
        return self._send(request, self.timeout)

    def fetch_bytes(self, url: str, *, headers: dict | None = None,
                    max_bytes: int | None = None) -> tuple:
        """GET 一个 URL，返回 ``(status, resp_headers, body)``。

        能进 Keep-Alive 池就进（冷 TLS 握手 8–9s vs 复用 0.4–1.2s）；子类化或实例
        级覆写了 ``open_stream`` 时必须绕开池，否则测试替身（本地假服务、故障注入）
        的行为会与旧版不一致。判据与 :meth:`get` 完全一致。
        """
        merged = {"User-Agent": USER_AGENT, "Accept-Encoding": "identity",
                  **(headers or {})}
        pooled = (type(self).open_stream is HttpTransport.open_stream
                  and "open_stream" not in self.__dict__)
        if pooled:
            return self._keepalive.request(url, headers=merged, timeout=self.timeout,
                                           max_bytes=max_bytes)
        with self.open_stream(url, merged) as response:
            status = getattr(response, "status", 200)
            body = response.read(max_bytes) if max_bytes else response.read()
            return status, dict(response.headers.items()), body

    @staticmethod
    def ticks(started: float) -> int:
        """Seconds, rounded up and clamped to the frozen 1..512 contract."""
        return max(1, min(512, math.ceil(time.monotonic() - started)))

    def get(self, origin, path, request, cancelled, *, headers: dict | None = None):
        """oa_discovery transport protocol (used by OpenAlexSourceAdapter).

        ``headers`` 是可选附加头（例如 OpenAlex 的 ``Authorization: Bearer``）。
        **path 契约不变**：仍是 ``origin.rstrip('/') + path``，凭证绝不进 URL。
        """
        if cancelled():
            raise RuntimeError("cancelled")
        started = time.monotonic()
        url = origin.rstrip("/") + path
        # 只有"没有被子类化 / 没有在实例上打补丁"的 HttpTransport 才走连接池：
        # 测试替换 open_stream 时（本地假服务、故障注入），行为必须与旧版一致。
        pooled = (type(self).open_stream is HttpTransport.open_stream
                  and "open_stream" not in self.__dict__)
        try:
            if pooled:
                status, resp_headers, body = self._keepalive.request(
                    url, headers={"Accept": "application/json", **(headers or {})},
                    timeout=self.timeout, max_bytes=oa_discovery.MAX_BODY + 1)
            else:
                with self.open_stream(url, {"Accept": "application/json",
                                            **(headers or {})}) as response:
                    body = response.read(oa_discovery.MAX_BODY + 1)
                    status = getattr(response, "status", 200)
                    resp_headers = dict(response.headers.items())
        except urllib.error.HTTPError as exc:
            return oa_discovery.Response(origin, path, exc.code, dict(exc.headers or {}), b"",
                                         self.ticks(started), "HTTP_ERROR")
        except KeepAliveError as exc:
            return oa_discovery.Response(origin, path, None, {}, b"",
                                         self.ticks(started), type(exc).__name__)
        except (urllib.error.URLError, OSError) as exc:
            return oa_discovery.Response(origin, path, None, {}, b"",
                                         self.ticks(started), type(exc).__name__)
        return oa_discovery.Response(origin, path, status, resp_headers, body,
                                     self.ticks(started))


class _HeaderTransport:
    """把固定请求头（API Key）附加到共享 transport 上，URL 保持干净。

    OpenAlex 的 ``OPENALEX_API_KEY`` 只走 ``Authorization`` 头；这里做一层薄包装，
    既不复用全局 transport 污染其它源，也不改 ``oa_discovery`` 的 path 契约。
    """

    mode = "HTTP"

    def __init__(self, inner, headers: dict) -> None:
        self.inner = inner
        self.headers = dict(headers or {})

    def open_stream(self, url: str, headers: dict | None = None):
        return self.inner.open_stream(url, {**self.headers, **(headers or {})})

    def get(self, origin, path, request, cancelled):
        try:
            return self.inner.get(origin, path, request, cancelled, headers=self.headers)
        except TypeError:
            # 兼容只接受 4 个位置参数的旧式 transport 桩：宁可丢 Key，也不能崩。
            return self.inner.get(origin, path, request, cancelled)

    def ticks(self, started: float) -> int:
        return self.inner.ticks(started)




class GenericOpenPDFAdapter:
    """Direct public PDF URLs (Europe PMC / BHL / Internet Archive and friends)."""

    name = "generic_open_pdf"

    def __init__(self, urls: list | None = None, *, enabled: bool = True) -> None:
        self.urls = list(urls or [])
        self.enabled = enabled

    def fetch(self, *, doi: str, **kwargs) -> SourceResult:
        rows = [Candidate(self.name, sanitize_url(url), doi=doi, note="direct")
                for url in self.urls if url]
        return SourceResult(self.name, "CANDIDATES" if rows else "NO_CANDIDATE", rows)


class LastResortShadowAdapter:
    """L2 最后备选（ADR-0005）：用户确认开启 + L1 已穷尽，两个条件同时成立才解析。

    **三重门控**，缺一不可：

    1. ``enabled`` —— 来自 ``PortableConfig.enable_shadow_library_fallback``（默认关闭，
       打开必须先过 ``SHADOW_FALLBACK_RISK_NOTICE`` 风险告知闸门）；
    2. ``l1_exhausted=True`` —— 调用方必须明示"L1 合法渠道全部跑完且留痕"；
    3. 有 ``transport`` —— 没有传输层时只回 ``NO_CANDIDATE``，绝不自己开 socket。

    它只做*链接解析*：镜像落地页里的 PDF 直链由
    :mod:`litman.acquisition.shadow_scihub` 提取，真正的下载/校验/归档仍走
    ``StreamDownloader`` + ``validate_candidate``。命中验证码只回
    ``CAPTCHA_REQUIRED``，绝不识别或绕过。

    无参构造 ``LastResortShadowAdapter()`` 与 ``LastResortShadowAdapter(enabled=True)``
    的行为对旧调用方逐字节兼容：前者永远 ``SKIPPED_DISABLED``，后者在没传
    ``l1_exhausted=True`` 时永远 ``NO_CANDIDATE`` + ``skipped=True``。
    """

    name = "scihub"

    def __init__(self, *, enabled: bool = False, transport=None, mirrors=None,
                 pool=None, limiter=None, max_mirrors: int = 5, retries: int = 1,
                 sleep=time.sleep) -> None:
        self.enabled = enabled
        self.transport = transport
        self.mirrors = list(mirrors) if mirrors else None
        self.max_mirrors = max(1, int(max_mirrors))
        self.retries = max(0, int(retries))
        self.sleep = sleep
        # 惰性创建：镜像池与限速器按进程共享，未真正用到 L2 时零副作用。
        self._pool = pool
        self._limiter = limiter

    def _shared(self) -> tuple:
        """返回 ``(pool, limiter)``；首次调用时才构造，之后进程内共享。"""
        from .shadow_scihub import MirrorPool, RateLimiter

        if self._pool is None:
            self._pool = MirrorPool(self.mirrors or self._mirrors_from_env())
        if self._limiter is None:
            self._limiter = RateLimiter(sleep=self.sleep)
        return self._pool, self._limiter

    def _mirrors_from_env(self) -> list:
        """该 L2 源的默认镜像池（子类换内核时一并换这里）。"""
        from .shadow_scihub import mirrors_from_env

        return mirrors_from_env()

    def _resolve(self, doi: str, isbn: str = ""):
        """调内核拿解析结果；``libgen`` / ``annas_archive`` 子类覆盖这一处。

        返回对象只需要四个字段：``ok`` / ``reason`` / ``candidates`` / ``mirror``
        ——三种内核的结果 dataclass 都同形，所以 fetch 的那套映射逻辑只写一遍。
        """
        from .shadow_scihub import resolve_scihub_candidates

        pool, limiter = self._shared()
        return resolve_scihub_candidates(
            doi, transport=self.transport, pool=pool, limiter=limiter,
            mirrors=self.mirrors, max_mirrors=self.max_mirrors, retries=self.retries,
            sleep=self.sleep)

    @property
    def pool(self):
        """共享镜像池（诊断/测试用；未使用过 L2 时不创建）。"""
        return self._pool

    def fetch(self, *, doi: str = "", isbn: str = "", l1_exhausted: bool = False,
              **kwargs) -> SourceResult:
        if not self.enabled:
            return SourceResult(self.name, "SKIPPED_DISABLED", [],
                                "L2 last resort: 开关未开启（enable_shadow_library_fallback）",
                                skipped=True)
        if not l1_exhausted:
            return SourceResult(
                self.name, "NO_CANDIDATE", [],
                "L2 last resort: requires L1 exhaustion before fetching", skipped=True)
        doi = str(doi or "").strip()
        isbn = str(isbn or "").strip()
        if not doi and not isbn:
            return SourceResult(self.name, "NO_CANDIDATE", [],
                                "L2 last resort: 缺少 DOI 或传输层", skipped=True)
        if self.transport is None:
            return SourceResult(self.name, "NO_CANDIDATE", [],
                                "L2 last resort: 缺少 DOI 或传输层", skipped=True)

        resolved = self._resolve(doi, isbn)
        if resolved.ok:
            # 落地页所在的镜像域就是 PDF 直链唯一认的 Referer（实测：跨主机的
            # PDF 主机只放行"来自镜像"的请求）。只取源站根地址，不带路径/查询。
            referer = referer_origin(resolved.mirror) or None
            rows = [Candidate(self.name, sanitize_url(url), doi=doi or None, note="l2_mirror",
                              referer=referer)
                    for url in resolved.candidates if url]
            deduped, seen = [], set()
            for row in rows:
                if row.url in seen:
                    continue
                seen.add(row.url)
                deduped.append(row)
            return SourceResult(self.name, "CANDIDATES", deduped, "L2 镜像解析命中")
        if resolved.reason == "not_found":
            return SourceResult(self.name, "NOT_FOUND", [],
                                "L2 镜像库未收录该 DOI")
        if resolved.reason == "captcha":
            return SourceResult(self.name, "CAPTCHA_REQUIRED", [],
                                "命中人机验证页：需人工在浏览器中处理，程序不绕过验证码")
        if resolved.reason == "no_pdf":
            return SourceResult(self.name, "NO_CANDIDATE", [],
                                "镜像落地页没有 PDF 直链")
        if resolved.reason == "cancelled":
            return SourceResult(self.name, "NO_CANDIDATE", [], "L2 解析已取消", skipped=True)
        return SourceResult(self.name, "TRANSPORT_ERROR", [],
                            "镜像不可达（%s）" % (resolved.kind or "other"))


# --------------------------------------------------------------------------- #
# 共享基础设施（V2.3-T1 起）：候选/结果数据结构、URL 归一化与排序、传输层，
# 以及各内置来源共用的解析助手。
#
# 7 个内置来源的适配器已经迁到 ``litman.acquisition.builtin_sources``，本模块在
# 文件末尾用 PEP 562 的模块级 ``__getattr__`` 惰性再导出，既保证
# ``from litman.acquisition.sources import EuropePMCSourceAdapter`` 继续可用，
# 又避免 ``sources`` ↔ ``builtin_sources`` 的循环导入。
# --------------------------------------------------------------------------- #
_HTML_LANDING_SKIP = True

# 高风控出版商：能拿到 PDF 最好，但排在开放仓储后面（先易后难）。
PUBLISHER_HOSTS = (
    "onlinelibrary.wiley.com", "sciencedirect.com", "cell.com", "pnas.org",
    "springer.com", "nature.com", "tandfonline.com", "academic.oup.com",
)
OPEN_REPOSITORY_HOSTS = ("hal.science", "zenodo.org", "biorxiv.org", "medrxiv.org",
                         "arxiv.org", "plos.org",
                         "peerj.com", "mdpi.com", "europepmc.org", "ncbi.nlm.nih.gov",
                         "openaire.eu", "figshare.com", "datadryad.org", "archive.org")
# 子域名形态的机构库（eprints.soton.ac.uk / strathprints.strath.ac.uk …）：
# 用"主机名包含 token"判断，不能用后缀匹配。
OPEN_REPOSITORY_TOKENS = ("eprints", "strathprints", "research-repository", "ir.lib")
# 抓取型聚合站：能下就用，但排在真正的机构库之后（它们自己也常被 Cloudflare 拦）。
SECONDARY_HOSTS = ("core.ac.uk",)
# OpenAlex 官方全文托管：与出版商完全无关的合法副本，排最高优先级。
# 注意：这个域名要带 Authorization 才能取到 PDF，鉴权头由下载器按域名附加，
# **绝不**出现在 URL / 候选 / 日志里。
OPENALEX_CONTENT_HOST = "content.openalex.org"

_PMC_PATH_RE = re.compile(r"/(?:articles|pmc/articles)/(?:PMC)?(\d+)", re.I)
_HAL_ITEM_RE = re.compile(r"^/(hal-\d+(?:v\d+)?)/?$", re.I)
_ARXIV_ABS_RE = re.compile(r"^/abs/(.+)$", re.I)
# BMC / SpringerOpen 的 CSL 计数与追踪链接，不是 PDF 本体
_BMC_TRACK_RE = re.compile(r"^/(?:counter|track)/pdf/(.+)$", re.I)


def normalize_pmcid(value) -> str:
    """``PMC3845118`` / ``3845118`` / ``pmc3845118`` → ``PMC3845118``；无效值返回空串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    match = re.search(r"(\d+)", text)
    return "PMC" + match.group(1) if match else ""


def pmc_pdf_url(pmcid: str) -> str:
    """Europe PMC 的公开 PDF 渲染直链（无需登录，PMC 开放获取子集）。"""
    return ("https://europepmc.org/backend/ptpmcrender.fcgi?accid=%s&blobtype=pdf"
            % normalize_pmcid(pmcid))


# 实测：``ptpmcrender.fcgi`` 在批量拉取时经常直接 403（反爬等待页），而 NCBI 与
# AWS Registry of Open Data 共同维护的 ``pmc-oa-opendata`` 桶是同内容的**匿名
# HTTPS 开放获取副本**：无需凭证、无需登录、不经过任何反爬校验，纯静态对象存储。
# 因此把它排在渲染端点前面（先直连对象存储，再退回 Europe PMC 渲染）。
PMC_OA_BUCKET = "https://pmc-oa-opendata.s3.amazonaws.com"


def pmc_s3_pdf_url(pmcid: str) -> str:
    """AWS 公开桶里的 PMC OA 包内 PDF：``{PMCID}.1/{PMCID}.1.pdf``。"""
    normalized = normalize_pmcid(pmcid)
    if not normalized:
        return ""                     # 无有效编号时绝不拼出一个 ".1/.1.pdf" 的坏 URL
    return "%s/%s.1/%s.1.pdf" % (PMC_OA_BUCKET, normalized, normalized)


def pmc_backup_pdf_url(pmcid: str) -> str:
    """PMC 站内备用直链（保留导出以兼容旧单测；默认链路不再使用）。"""
    return "https://pmc.ncbi.nlm.nih.gov/articles/%s/pdf/" % normalize_pmcid(pmcid)


def arxiv_pdf_url(arxiv_id: str) -> str:
    return "https://arxiv.org/pdf/%s.pdf" % str(arxiv_id or "").strip().strip("/")


_ARXIV_DOI_RE = re.compile(r"^10\.48550/arxiv\.(.+)$", re.I)


def arxiv_pdf_from_doi(doi: str) -> str:
    """``10.48550/arXiv.2301.00001`` → arXiv 的确定性 PDF 直链（无网络）。"""
    match = _ARXIV_DOI_RE.match(str(doi or "").strip())
    return arxiv_pdf_url(match.group(1)) if match else ""


def _host_is(host: str, domain: str) -> bool:
    host = (host or "").casefold()
    return host == domain or host.endswith("." + domain)


def _url_host(url: str) -> str:
    try:
        return (urllib.parse.urlsplit(url).hostname or "").casefold()
    except ValueError:
        return ""


def _normalize_one(url: str) -> tuple:
    """把一个 URL 归一化为 PDF 直链；返回 ``(url, note_or_None)``。

    只处理**公开、无凭证**的仓储落地页：PMC / HAL / arXiv。其它一律原样返回。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url, None
    host = (parts.hostname or "").casefold()
    path = parts.path or ""

    if _host_is(host, "ncbi.nlm.nih.gov"):
        match = _PMC_PATH_RE.search(path)
        if match:
            return pmc_pdf_url("PMC" + match.group(1)), "pmc_pdf"

    if _host_is(host, "europepmc.org"):
        if "ptpmcrender" in path.casefold():
            return url, "pmc_pdf"

    if _host_is(host, "hal.science"):
        match = _HAL_ITEM_RE.match(path)
        if match:
            direct = parts._replace(path="/%s/document" % match.group(1),
                                    query="", fragment="").geturl()
            return direct, "repo_pdf"
        if path.casefold().endswith((".pdf", "/document")):
            return url, "repo_pdf"

    if _host_is(host, "arxiv.org"):
        match = _ARXIV_ABS_RE.match(path)
        if match:
            return arxiv_pdf_url(match.group(1)), "arxiv_pdf"
        if path.casefold().startswith("/pdf/"):
            return url, "arxiv_pdf"

    # BMC / SpringerOpen：/counter/pdf/10.x/y 与 /track/pdf/10.x/y 只是计数/追踪入口，
    # 真正的开放获取直链是 /content/pdf/<doi>.pdf。
    if _host_is(host, "biomedcentral.com") or _host_is(host, "springeropen.com"):
        match = _BMC_TRACK_RE.match(path)
        if match:
            doi_part = match.group(1).strip("/")
            if not doi_part.casefold().endswith(".pdf"):
                doi_part += ".pdf"
            direct = parts._replace(path="/content/pdf/" + doi_part,
                                    query="", fragment="").geturl()
            return direct, "oa_pdf"
        if path.casefold().startswith("/content/pdf/") and path.casefold().endswith(".pdf"):
            return url, "oa_pdf"

    # 预印本：bioRxiv / medRxiv 的全文 PDF 是 ``…/<doi>.full.pdf``（``.full`` 不可省）。
    if _host_is(host, "biorxiv.org") or _host_is(host, "medrxiv.org"):
        lowered = path.casefold()
        if lowered.startswith("/content/10.1101/"):
            if lowered.endswith((".pdf", ".full.pdf")):
                return url, "preprint_pdf"
            direct = parts._replace(path=path.rstrip("/") + ".full.pdf",
                                    query="", fragment="").geturl()
            return direct, "preprint_pdf"

    # PLOS：文章页的 ``?id=`` 查询不是 PDF，``/article/file?id=…&type=printable`` 才是。
    if _host_is(host, "plos.org"):
        segments = [part for part in path.split("/") if part]
        if len(segments) >= 2 and segments[-1] == "article" and "file" not in segments:
            journal = "/".join(segments[:-1])
            query = urllib.parse.parse_qs(parts.query or "")
            doi_value = (query.get("id") or [""])[0]
            if doi_value:
                prefix = "/%s/article/file" % journal if journal else "/article/file"
                return ("https://journals.plos.org%s?id=%s&type=printable"
                        % (prefix, urllib.parse.quote(doi_value, safe="/")),
                        "oa_pdf")
        if path.casefold().endswith("/file") or "/article/file" in path.casefold():
            return url, "oa_pdf"

    # MDPI：/issn/volume/issue/article 需要补 ``/pdf``；已经是 ``/pdf`` 的不动。
    if _host_is(host, "mdpi.com"):
        segments = [part for part in path.split("/") if part]
        if segments and segments[-1].casefold() == "pdf":
            return url, "oa_pdf"
        numeric = sum(1 for part in segments if part.isdigit())
        if numeric >= 3 and len(segments) >= 4:
            direct = parts._replace(path=path.rstrip("/") + "/pdf",
                                    query="", fragment="").geturl()
            return direct, "oa_pdf"

    # Frontiers：``/articles/<doi>/full`` 是阅读页，``/pdf`` 才是全文。
    if _host_is(host, "frontiersin.org"):
        lowered = path.casefold()
        if lowered.startswith("/articles/") and lowered.endswith("/full"):
            direct = parts._replace(path=path[: -len("/full")] + "/pdf",
                                    query="", fragment="").geturl()
            return direct, "oa_pdf"
        if lowered.startswith("/articles/") and lowered.endswith("/pdf"):
            return url, "oa_pdf"

    # DOI 解析器：arXiv / bioRxiv 的 DOI 本身就能确定直链，不必先访问落地页。
    if _host_is(host, "doi.org") or _host_is(host, "dx.doi.org"):
        doi_part = urllib.parse.unquote(path.lstrip("/"))
        arxiv = arxiv_pdf_from_doi(doi_part)
        if arxiv:
            return arxiv, "arxiv_pdf"
        if doi_part.casefold().startswith("10.1101/"):
            return ("https://www.biorxiv.org/content/%s.full.pdf" % doi_part,
                    "preprint_pdf")

    return url, None


def is_open_repository_url(url: str) -> bool:
    """URL 是否落在已知**开放仓储**（非出版商付费墙）。

    Unpaywall 的 ``oa_locations`` 常常只有落地页、没有 ``url_for_pdf``；只有确认
    落地页属于开放仓储才值得拿去做一次单跳展开，出版商网页一律不动。
    """
    host = _url_host(url)
    if not host:
        return False
    if any(_host_is(host, domain) for domain in PUBLISHER_HOSTS):
        return False
    if any(_host_is(host, domain) for domain in OPEN_REPOSITORY_HOSTS):
        return True
    return any(token in host for token in OPEN_REPOSITORY_TOKENS)


class _LandingPageParser(HTMLParser):
    """只收三类线索：citation_pdf_url、alternate/application-pdf、正文里的 PDF 链接。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.meta_pdf = []
        self.alternate_pdf = []
        self.anchors = []

    def handle_starttag(self, tag, attrs):
        values = {str(key).lower(): (value or "") for key, value in attrs}
        if tag == "meta":
            name = (values.get("name") or values.get("property") or "").casefold()
            content = values.get("content") or ""
            if name == "citation_pdf_url" and content.strip():
                self.meta_pdf.append(content.strip())
        elif tag == "link":
            rel = (values.get("rel") or "").casefold().split()
            kind = (values.get("type") or "").casefold()
            href = values.get("href") or ""
            if href.strip() and "alternate" in rel and kind == "application/pdf":
                self.alternate_pdf.append(href.strip())
        elif tag == "a":
            href = values.get("href") or ""
            if href.strip():
                self.anchors.append(href.strip())


def extract_landing_pdf_urls(html: str, base_url: str, *, limit: int = 3) -> list:
    """从公开 OA 落地页里轻提取 PDF 直链（纯标准库，绝不执行页面脚本）。

    优先级：``<meta name="citation_pdf_url">`` → ``<link rel=alternate type=application/pdf>``
    → 正文 ``<a href>`` 中像 PDF 的链接（同主机或已知开放仓储）。

    只返回 ``http(s)`` 绝对地址，全部经 :func:`sanitize_url` 并按 ``limit`` 去重截断。
    """
    if not html or limit <= 0:
        return []
    parser = _LandingPageParser()
    try:
        parser.feed(str(html))
        parser.close()
    except Exception:  # noqa: BLE001 - 脏 HTML 不该让流水线炸掉
        pass

    base_host = _url_host(base_url)
    found: list = []

    def push(raw: str) -> None:
        if len(found) >= limit:
            return
        try:
            absolute = urllib.parse.urljoin(base_url, str(raw or "").strip())
            parts = urllib.parse.urlsplit(absolute)
        except ValueError:
            return
        if parts.scheme.casefold() not in ("http", "https") or not parts.hostname:
            return
        safe = sanitize_url(absolute)
        if safe and safe not in found:
            found.append(safe)

    for raw in parser.meta_pdf:
        push(raw)
    for raw in parser.alternate_pdf:
        push(raw)
    for raw in parser.anchors:
        if len(found) >= limit:
            break
        try:
            absolute = urllib.parse.urljoin(base_url, raw)
            parts = urllib.parse.urlsplit(absolute)
        except ValueError:
            continue
        if parts.scheme.casefold() not in ("http", "https") or not parts.hostname:
            continue
        path = (parts.path or "").casefold()
        if not (path.endswith(".pdf") or "/bitstream/" in path or "/download" in path
                or "/files/" in path or "viewcontent.cgi" in path
                or path.endswith("/pdf") or ".pdf?" in absolute.casefold()):
            continue
        host = (parts.hostname or "").casefold()
        same_host = host == base_host
        known_repo = any(_host_is(host, domain) for domain in OPEN_REPOSITORY_HOSTS) \
            or any(token in host for token in OPEN_REPOSITORY_TOKENS)
        if same_host or known_repo:
            push(absolute)
    return found


def _with_url(candidate: Candidate, url: str, note: str) -> Candidate:
    try:
        return replace(candidate, url=url, note=note)
    except TypeError:  # 非 Candidate 类型的替身：退回最小重建
        return Candidate(getattr(candidate, "source", "unknown"), url,
                         doi=getattr(candidate, "doi", None), note=note)


# 补充材料（supplementary / supporting information）不是正文：下下来只会
# 换来 INVALID_PDF，甚至 HTTP_202。figshare 是这类附件最常见的托管地。
_SUPPLEMENT_HOSTS = ("figshare.com",)
_SUPPLEMENT_PATH_MARKERS = ("supplementary_data", "supplemental_material",
                            "supporting_information")


def _is_supplementary_asset(url: str) -> bool:
    """URL 是否明显指向 figshare 上的补充材料（只看路径标记，不猜）。"""
    try:
        parts = urllib.parse.urlsplit(url or "")
    except ValueError:
        return False
    host = (parts.hostname or "").casefold()
    if not host:
        return False
    if not any(host == domain or host.endswith("." + domain) for domain in _SUPPLEMENT_HOSTS):
        return False
    path = (parts.path or "").casefold()
    return any(marker in path for marker in _SUPPLEMENT_PATH_MARKERS)


_EUROPEPMC_ARTICLE_RE = re.compile(r"/articles/pmc(\d+)", re.I)


def _europepmc_mirrors(candidates) -> list:
    """Europe PMC 的 ``/articles/pmcXXXX`` 补一条渲染端点候选。

    这类落地页本身归一化不出 PDF 直链（``_normalize_one`` 只认 ptpmcrender），
    于是整条候选被当成 HTML 落地页丢掉——补上 ``pmc_pdf_url`` 才能真的下到全文。

    V2.8 止损：不再追加 ``pmc.ncbi.nlm.nih.gov`` 的 ``pmc_pdf_backup`` 探测链接。
    实测 37 次请求 37 次返回 200 的 ``<title>Preparing to download ...</title>``
    反爬等待页，连带触发 37 次 ``peek_text``，白耗 74 次往返且 0 篇成功。
    ``pmc_backup_pdf_url()`` 本身仍导出，供外部按需使用。
    """
    mirrors, seen = [], set()
    for candidate in candidates or ():
        url = sanitize_url(getattr(candidate, "url", "") or "")
        if not url:
            continue
        try:
            path = urllib.parse.urlsplit(url).path or ""
        except ValueError:
            continue
        match = _EUROPEPMC_ARTICLE_RE.search(path)
        if not match:
            continue
        pmcid = "PMC" + match.group(1)
        # 先 AWS 公开桶（匿名对象存储，不经反爬），再 Europe PMC 渲染端点。
        for mirror, note in ((pmc_s3_pdf_url(pmcid), "pmc_pdf"),
                             (pmc_pdf_url(pmcid), "pmc_pdf")):
            key = mirror.casefold()
            if key in seen or key == url.casefold():
                continue
            seen.add(key)
            mirrors.append(Candidate("pmc", mirror,
                                     doi=getattr(candidate, "doi", None), note=note))
    return mirrors


def normalize_candidate_urls(candidates, *, drop_html_landing: bool = _HTML_LANDING_SKIP) -> list:
    """落地页 → PDF 直链；无法归一化的纯 HTML 落地页在多源聚合中直接丢弃。

    ``drop_html_landing=False`` 时保留原始行为（单源模式仍允许尝试落地页）。
    """
    normalized = []
    pool = list(candidates or ())
    # Europe PMC 的 /articles/pmcXXXX 额外补 PMC 直链与 NCBI 镜像（去重后追加）。
    pool.extend(_europepmc_mirrors(pool))
    for candidate in pool:
        url = sanitize_url(getattr(candidate, "url", "") or "")
        if not url:
            continue
        if _is_supplementary_asset(url):
            continue       # 附件不是正文，试了只会拿到 HTTP_202 / INVALID_PDF
        direct, note = _normalize_one(url)
        if direct != url:
            normalized.append(_with_url(candidate, direct, note or getattr(candidate, "note", "")))
            continue
        current = getattr(candidate, "note", "") or ""
        if note:
            normalized.append(_with_url(candidate, url, note))
            continue
        if current == "oa_landing":
            path = urllib.parse.urlsplit(url).path.casefold()
            if path.endswith(".pdf"):
                normalized.append(_with_url(candidate, url, "oa_pdf"))
            elif drop_html_landing:
                continue  # 无谓地下载一个网页只会换来 INVALID_PDF
            else:
                normalized.append(candidate)
            continue
        normalized.append(candidate)
    return normalized


def candidate_priority(candidate) -> int:
    """-1=OpenAlex 官方托管全文，0=开放仓储直链，1=机构库/其它开放源，2=聚合站与高风控出版商。

    V2.5 的唯一变更是把 ``content.openalex.org`` 单列到 ``-1``：它是"一次 GET
    就出 PDF"的官方托管，必须严格高于欧洲 PMC / arXiv / PMC——这三者仍是 0，
    保持既有排序契约（欧洲 PMC 的 ``ptpmcrender.fcgi`` 仍会被试，只是不再抢在
    官方托管之前）。
    """
    note = (getattr(candidate, "note", "") or "").casefold()
    host = _url_host(getattr(candidate, "url", "") or "")
    if note == "openalex_content_pdf" or _host_is(host, OPENALEX_CONTENT_HOST):
        return -1
    if note in ("pmc_pdf", "arxiv_pdf"):
        return 0
    # V2.9 机构 TDM：一次 GET 就出 PDF，比出版商网页可靠得多，但配额最贵、
    # 且是否真能出 PDF 取决于机构合同，所以严格排在免费 OA（-1/0）之后、
    # 高风控出版商网页（2）之前。
    if note in ("wiley_tdm_pdf", "elsevier_tdm_pdf"):
        return 1
    if _host_is(host, "api.wiley.com") or _host_is(host, "api.elsevier.com"):
        return 1
    if _host_is(host, "europepmc.org"):
        return 0
    if _host_is(host, "arxiv.org"):
        return 0
    if _host_is(host, "ncbi.nlm.nih.gov"):
        return 0
    for domain in SECONDARY_HOSTS:
        if _host_is(host, domain):
            return 2
    for domain in PUBLISHER_HOSTS:
        if _host_is(host, domain):
            return 2
    if note == "repo_pdf":
        return 1
    for domain in OPEN_REPOSITORY_HOSTS:
        if _host_is(host, domain):
            return 1
    if any(token in host for token in OPEN_REPOSITORY_TOKENS):
        return 1
    return 1


def rank_candidates(candidates) -> list:
    """按可靠度排序并按归一化 URL 去重（稳定排序：同优先级保持原相对次序）。"""
    seen = set()
    unique = []
    for candidate in candidates or ():
        url = getattr(candidate, "url", "") or ""
        key = url.casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
    return sorted(unique, key=candidate_priority)


def _status_code(status) -> str:
    if status is None:
        return "TRANSPORT_ERROR"
    if status == 403:
        return "FORBIDDEN"
    if status == 404:
        return "NOT_FOUND"
    if status == 429:
        return "RATE_LIMITED"
    if isinstance(status, int) and status >= 500:
        return "SERVICE_UNAVAILABLE"
    return "HTTP_%s" % status


class _JsonSourceAdapter:
    """官方 JSON API 的公共骨架：只读、限长、异常一律转成 SourceResult。"""

    name = "json"
    enabled = True
    default_base = ""
    max_body = 512 * 1024

    def __init__(self, transport, *, base_url: str | None = None,
                 enabled: bool = True) -> None:
        self.transport = transport
        self.base_url = str(base_url or self.default_base).rstrip("/")
        self.enabled = bool(enabled)

    def _get_json(self, url: str, *, headers: dict | None = None) -> tuple:
        """返回 ``(payload, error_code, http_status)``；成功时 ``error_code`` 为 None。

        200 + 空响应体单独归类为 :data:`EMPTY_RESPONSE`，**不再**当成
        ``INVALID_RESPONSE``：BHL API v3 查无此 DOI 时回的正是 `HTTP 200` +
        `b""`，把它报成"响应非法"会让一次正常的"没收录"看起来像接口坏了。
        非空但解析不了的正文仍然是 ``INVALID_RESPONSE``（那是真的坏响应）。
        """
        request_headers = {"Accept": "application/json", **(headers or {})}
        fetch = getattr(self.transport, "fetch_bytes", None)
        if callable(fetch):
            try:
                status, _resp_headers, body = fetch(url, headers=request_headers,
                                                    max_bytes=self.max_body)
            except KeepAliveError:
                return None, "TRANSPORT_ERROR", None
            except urllib.error.HTTPError as exc:
                return None, _status_code(exc.code), exc.code
            except (urllib.error.URLError, OSError, ValueError):
                return None, "TRANSPORT_ERROR", None
            if status != 200:
                return None, _status_code(status), status
            if not bytes(body or b"").strip():
                return None, EMPTY_RESPONSE, status
            try:
                return json.loads(body.decode("utf-8", "replace")), None, status
            except ValueError:
                return None, "INVALID_RESPONSE", status
        try:
            response = self.transport.open_stream(url, request_headers)
        except urllib.error.HTTPError as exc:
            return None, _status_code(exc.code), exc.code
        except (urllib.error.URLError, OSError, ValueError):
            return None, "TRANSPORT_ERROR", None
        with response:
            status = getattr(response, "status", 200)
            try:
                body = response.read(self.max_body)
            except (OSError, ConnectionError):
                return None, "TRANSPORT_ERROR", status
        if status != 200:
            return None, _status_code(status), status
        if not bytes(body or b"").strip():
            return None, EMPTY_RESPONSE, status
        try:
            return json.loads(body.decode("utf-8", "replace")), None, status
        except ValueError:
            return None, "INVALID_RESPONSE", status


# --------------------------------------------------------------------------- #
# OpenAIRE / CORE / BHL 的共享解析助手（适配器本体在 builtin_sources/）。
# 三个都只走官方接口；CORE 与 BHL 需要 Key → 没 Key 就**禁用**（零请求），
# Key 只从环境变量读，绝不进 URL / Candidate / 日志。
# --------------------------------------------------------------------------- #
# 纯跳转页 / 元数据页：不是 PDF，下载了只会得到 HTML。
_REDIRECT_HOSTS = ("doi.org", "dx.doi.org", "pubmed.ncbi.nlm.nih.gov", "dblp.org",
                   "semanticscholar.org", "openaire.eu", "core.ac.uk")


def _looks_like_pdf_link(url: str) -> bool:
    """粗筛：`.pdf` 结尾，或落在已知的 PDF 端点形态上。"""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").casefold()
    path = (parts.path or "").casefold()
    query = (parts.query or "").casefold()
    if not host or any(_host_is(host, blocked) for blocked in _REDIRECT_HOSTS):
        return False
    if path.endswith(".pdf"):
        return True
    if any(token in path for token in ("/bitstream/", "/document", "article-pdf",
                                       "/content/pdf/")):
        return True
    if "pdf=render" in query or "blobtype=pdf" in query:
        return True
    if _host_is(host, "biomedcentral.com") or _host_is(host, "springeropen.com"):
        return True
    for domain in OPEN_REPOSITORY_HOSTS:
        if _host_is(host, domain):
            return True
    return any(token in host for token in OPEN_REPOSITORY_TOKENS)


def _iter_strings(value) -> list:
    """把 str / list / dict 里所有 URL 形状的字符串摊平。"""
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        out = []
        for item in value:
            out.extend(_iter_strings(item))
        return out
    if isinstance(value, dict):
        out = []
        for item in value.values():
            out.extend(_iter_strings(item))
        return out
    return []


# OpenAIRE Graph v2 的 `accessRight` 遵循 COAR 词表：真正表示"开放获取"的是
# **编码**（`{"code": "c_abf2", "label": "OPEN"}`），不是 label 本身。只认 label
# 会让线上 100% 的开放链接被静默跳过——所以 code 与 label 都要看过。
OPEN_ACCESS_TOKENS = frozenset({
    "OPEN", "OPEN ACCESS", "OA", "OPEN_SOURCE", "C_ABF2", "UNKNOWN",
})
CLOSED_ACCESS_TOKENS = frozenset({
    "CLOSED", "RESTRICTED", "EMBARGO", "C_14CB", "C_16EC", "C_F1CF",
    "C_2F6D", "METADATA_ONLY", "C_1FBB",
})

# OpenAIRE 的部分记录把 DOI 写成 `https://doi.org/10.x/y` 或 `doi:10.x/y`。
_DOI_URL_PREFIXES = ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/",
                     "http://dx.doi.org/", "doi:")


def _clean_doi_value(value) -> str:
    text = str(value or "").strip()
    lowered = text.casefold()
    for prefix in _DOI_URL_PREFIXES:
        if lowered.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    return text.strip().strip("<>").strip()


def _access_tokens(instance: dict) -> list:
    """取出该 instance 上所有可用的访问权标记（code / label / 字符串形态）。"""
    raw = instance.get("accessRight")
    tokens = []

    def push(value):
        if isinstance(value, str) and value.strip():
            tokens.append(" ".join(value.split()).upper())

    if isinstance(raw, dict):
        push(raw.get("code"))
        push(raw.get("label"))
    else:
        push(raw)
    # 少数记录把访问权平铺在 instance 层
    push(instance.get("accessRightCode"))
    push(instance.get("accessRightLabel"))
    return tokens


def _is_open_access(instance: dict) -> bool:
    """只要任一标记命中开放集合就放行；仅明确闭源才跳过；无信号按放行处理。"""
    tokens = _access_tokens(instance)
    if any(token in OPEN_ACCESS_TOKENS for token in tokens):
        return True
    if any(token in CLOSED_ACCESS_TOKENS for token in tokens):
        return False
    return True


def _pid_values(record: dict) -> list:
    """从 OpenAIRE 形状的记录里取出所有 DOI 值（兼容 pid / pids / doi）。"""
    values = []
    raw = record.get("pids") or record.get("pid")
    for item in (raw if isinstance(raw, list) else [raw]):
        if isinstance(item, dict):
            scheme = str(item.get("scheme") or "").casefold()
            value = _clean_doi_value(item.get("value"))
            if value and (not scheme or scheme == "doi"):
                values.append(value)
        elif isinstance(item, str) and item.strip():
            values.append(_clean_doi_value(item))
    plain = _clean_doi_value(record.get("doi"))
    if plain:
        values.append(plain)
    return values








class SourceChain:
    def __init__(self, adapters, config: PortableConfig, *, sleep=time.sleep,
                 min_interval_seconds: float = 1.0, max_attempts: int = 2,
                 health=None) -> None:
        by_name = {adapter.name: adapter for adapter in adapters}
        order = [name for name in config.source_order if name in by_name]
        order += [a.name for a in adapters if a.name not in config.source_order]
        # ADR-0005 第 2 条：L2 影子库永远排在最后——source_order 只调 L1 内部的先后，
        # 不能把兜底源挪到合法渠道前面。
        order = ([n for n in order if n not in LAST_RESORT_SOURCES]
                 + [n for n in order if n in LAST_RESORT_SOURCES])
        self.order = [by_name[name] for name in order]
        self.sleep = sleep
        self.min_interval = min_interval_seconds
        self.max_attempts = max_attempts
        self._last_call = 0.0
        # V4.3-W38A：按源熔断。冷却期的源直接跳过真实请求，并在 trail 里留
        # ``COOLDOWN_SKIPPED``（附剩余秒数）。**不影响 L1/L2 门控**——它只是让
        # "明知会被 429 的请求"不发出，不是给 L2 提前开门。
        self.health = health if health is not None else SourceHealthTracker()

    def run(self, **kwargs) -> tuple:
        """Return (result, trail). Trail records every source and why it moved on.

        L2 最后备选恒排链尾（``__init__`` 已保证），只有在前面所有 L1 都未命中时
        才会走到它；到它时显式传 ``l1_exhausted=True``——"L1 已穷尽"是它的第二道
        门控，不能靠调用顺序隐含。
        """
        trail = []
        for adapter in self.order:
            is_l2 = adapter.name in LAST_RESORT_SOURCES
            if not getattr(adapter, "enabled", True):
                trail.append({"source": adapter.name, "code": "SKIPPED_DISABLED"})
                continue
            allowed, cooling = self.health.admit(adapter.name)
            if not allowed:
                trail.append({"source": adapter.name, "code": "COOLDOWN_SKIPPED",
                              "cooldown_remaining": cooling,
                              "detail": _cooldown_detail(cooling)})
                continue
            self._throttle()
            attempt = 0
            while True:
                attempt += 1
                result = self._fetch_once(adapter, kwargs, l1_exhausted=is_l2)
                self.health.record(adapter.name, code=result.code,
                                   http_status=result.http_status)
                trail.append({"source": adapter.name, "code": result.code,
                              "attempt": attempt, "skipped": result.skipped,
                              "http_status": result.http_status,
                              "detail": result.detail[:160]})
                if result.ok or result.code not in RETRYABLE_CODES or attempt >= self.max_attempts:
                    break
                self.sleep(min(2.0 ** attempt, 8.0))
            if result.ok:
                return result, trail
        return SourceResult("chain", "NO_SOURCE_AVAILABLE", [], "all sources skipped or failed"), trail

    @staticmethod
    def _fetch_once(adapter, kwargs: dict, *, l1_exhausted: bool = False) -> SourceResult:
        """调一次 ``adapter.fetch``；L2 适配器额外带 ``l1_exhausted=True``。

        只认 ``fetch`` 的**旧签名**（不接受 ``l1_exhausted``）时退化成不带该参数的
        调用——那是外部桩的定义问题，不该让 L2 门控把整条链弄崩。
        """
        if not l1_exhausted:
            return adapter.fetch(**kwargs)
        try:
            return adapter.fetch(l1_exhausted=True, **kwargs)
        except TypeError as exc:
            if "l1_exhausted" not in str(exc):
                raise
        return adapter.fetch(**kwargs)

    def lookup(self, doi: str, *, target: str = "A", batch_id: str | None = None,
               item_id: str = "0") -> SourceResult:
        """Convenience wrapper for one DOI lookup (used by the v2 pipeline).

        Keeps the trail out of the caller's way; callers that need the per-source
        reasoning should call :meth:`run` directly.
        """
        result, _trail = self.run(doi=doi, target=target,
                                  batch_id=batch_id or "0" * 64, item_id=item_id)
        return result

    @staticmethod
    def _safe_fetch(adapter, kwargs: dict, *, l1_exhausted: bool = False) -> tuple:
        """单个适配器的一次取候选：异常就地转成 ``(None, exc)``，绝不外溢。"""
        try:
            return SourceChain._fetch_once(adapter, kwargs, l1_exhausted=l1_exhausted), None
        except Exception as exc:  # noqa: BLE001 - 单源异常不得中断聚合
            return None, exc

    def collect_candidates(self, doi: str, *, target: str = "A", batch_id: str | None = None,
                           item_id: str = "0", skip_sources=None) -> tuple:
        """问遍所有已启用源，合并、归一化、排序后返回 ``(candidates, trail)``。

        单源出错/超时/限流只写进 trail，绝不中断其它源——这正是"多给几条合法
        线索"的意义。``run()`` / ``lookup()`` 的行为保持不变（首个可用源即返回）。

        V2.4 起两条提速路径：

        * ``min_interval <= 0`` 且活跃源 > 1 时**并行**扇出（最多 6 个线程），
          仍按 ``self.order`` 顺序确定性收集——串行 9 源 ~33s 就是这么省掉的；
        * ``skip_sources`` 用于跳过已被批量预取覆盖的源（``openalex_content`` /
          ``openalex``），避免同一条 DOI 重复往返。

        有 ``min_interval > 0`` 时限流语义优先，仍走原串行路径。

        **L2 绝不出现在这里的 active 列表里。** 影子库必须等 L1 全部跑完并留痕之后
        才允许尝试（见 :meth:`collect_last_resort_candidates`）；把它混进并行扇出
        等于给 L2 提前开门，也会污染 L1 候选的排序。
        """
        skip = {str(name).casefold() for name in (skip_sources or ())}
        trail = []
        merged = []
        active = []
        for adapter in self.order:
            if adapter.name in LAST_RESORT_SOURCES:
                # 停用记 SKIPPED_DISABLED（旧行为），启用记"等 L1 穷尽"——两种都不发请求。
                trail.append({"source": adapter.name,
                              "code": "SKIPPED_DISABLED"
                              if not getattr(adapter, "enabled", True)
                              else "DEFERRED_UNTIL_L1_EXHAUSTED"})
                continue
            if not getattr(adapter, "enabled", True):
                trail.append({"source": adapter.name, "code": "SKIPPED_DISABLED"})
                continue
            if str(adapter.name).casefold() in skip:
                trail.append({"source": adapter.name, "code": "SKIPPED_PREFETCHED"})
                continue
            allowed, cooling = self.health.admit(adapter.name)
            if not allowed:
                # 冷却期：一个请求都不发。留痕要带剩余秒数——诊断面板上"这个源
                # 还要 42 秒才恢复"和"这个源坏了"是两种完全不同的处置。
                trail.append({"source": adapter.name, "code": "COOLDOWN_SKIPPED",
                              "cooldown_remaining": cooling,
                              "detail": _cooldown_detail(cooling)})
                continue
            active.append(adapter)

        kwargs = {"doi": doi, "target": target,
                  "batch_id": batch_id or "0" * 64, "item_id": item_id}
        rows = self._fetch_all(active, kwargs)
        for adapter, (result, exc) in rows:
            if exc is not None or result is None:
                # 异常本身也是"这个源现在不通"的证据：按传输故障记账，连续够多次
                # 就进冷却，别让后面上千条继续一条条撞同一个死源。
                self.health.record(adapter.name, code="TRANSPORT_ERROR")
                trail.append({"source": adapter.name, "code": "SOURCE_ERROR",
                              "detail": type(exc).__name__ if exc is not None else "None"})
                continue
            self.health.record(adapter.name, code=result.code,
                               http_status=result.http_status)
            trail.append({"source": adapter.name, "code": result.code,
                          "skipped": result.skipped, "http_status": result.http_status,
                          "detail": (result.detail or "")[:160]})
            merged.extend(list(result.candidates or ()))
        return rank_candidates(normalize_candidate_urls(merged)), trail

    def _fetch_all(self, active: list, kwargs: dict) -> list:
        """并行或串行执行；返回的 ``(adapter, (result, exc))`` 顺序恒等于 ``active``。"""
        if len(active) <= 1 or self.min_interval > 0:
            rows = []
            for adapter in active:
                self._throttle()
                rows.append((adapter, self._safe_fetch(adapter, kwargs)))
            return rows

        from concurrent.futures import ThreadPoolExecutor

        rows = []
        # 并行路径不做节流（min_interval <= 0 时本来也没有等待）。
        with ThreadPoolExecutor(max_workers=min(len(active), 6)) as pool:
            submitted = [(adapter, pool.submit(self._safe_fetch, adapter, kwargs))
                         for adapter in active]
            for adapter, future in submitted:
                try:
                    rows.append((adapter, future.result()))
                except Exception as exc:  # noqa: BLE001 - 线程池自身异常也不外溢
                    rows.append((adapter, (None, exc)))
        return rows

    def _throttle(self) -> None:
        now = time.monotonic()
        wait = self.min_interval - (now - self._last_call)
        if wait > 0:
            self.sleep(wait)
        self._last_call = time.monotonic()

    # ── L2 最后备选（ADR-0005）─────────────────────────────────────────────── #
    @property
    def last_resort_adapters(self) -> list:
        return [adapter for adapter in self.order if adapter.name in LAST_RESORT_SOURCES]

    @property
    def has_enabled_last_resort(self) -> bool:
        """链上是否有**已开启**的 L2 适配器。调用方据此决定要不要进阶段 C。"""
        return any(bool(getattr(adapter, "enabled", False))
                   for adapter in self.last_resort_adapters)

    def collect_last_resort_candidates(self, doi: str, *, target: str = "A",
                                       batch_id: str | None = None, item_id: str = "0",
                                       l1_exhausted: bool = False,
                                       only_sources=None) -> tuple:
        """L2 兜底候选：返回 ``(candidates, trail)``。

        两道短路都在发请求之前完成，因此"没穷尽 L1"和"开关关着"两种情况下
        **零网络请求**：

        * ``l1_exhausted=False`` → ``SKIPPED_L1_NOT_EXHAUSTED``；
        * 适配器未启用 → ``SKIPPED_DISABLED``。

        只有同时满足 ``l1_exhausted=True`` 且适配器启用，才会真的解析镜像。
        返回的候选**保留 Sci-Hub 链接打分顺序**：这里不做 L1 的
        ``rank_candidates``（那套规则会给出版商降权、按主机归类），L2 只需要
        "可信度最高的直链在前面"。
        """
        allowed = None
        if only_sources:
            allowed = {str(name).casefold() for name in only_sources
                       if str(name or "").strip()}
        adapters = [adapter for adapter in self.last_resort_adapters
                    if allowed is None or adapter.name.casefold() in allowed]
        trail: list = []
        if not l1_exhausted:
            for adapter in adapters:
                trail.append({"source": adapter.name, "code": "SKIPPED_L1_NOT_EXHAUSTED"})
            return [], trail

        kwargs = {"doi": doi, "target": target,
                  "batch_id": batch_id or "0" * 64, "item_id": item_id}
        rows: list = []
        for adapter in adapters:
            if not getattr(adapter, "enabled", True):
                trail.append({"source": adapter.name, "code": "SKIPPED_DISABLED"})
                continue
            allowed_health, cooling = self.health.admit(adapter.name)
            if not allowed_health:
                trail.append({"source": adapter.name, "code": "COOLDOWN_SKIPPED",
                              "cooldown_remaining": cooling,
                              "detail": _cooldown_detail(cooling)})
                continue
            self._throttle()
            result, exc = self._safe_fetch(adapter, kwargs, l1_exhausted=True)
            if exc is not None or result is None:
                self.health.record(adapter.name, code="TRANSPORT_ERROR")
                trail.append({"source": adapter.name, "code": "SOURCE_ERROR",
                              "detail": type(exc).__name__ if exc is not None else "None"})
                continue
            self.health.record(adapter.name, code=result.code,
                               http_status=result.http_status)
            trail.append({"source": adapter.name, "code": result.code,
                          "skipped": result.skipped, "http_status": result.http_status,
                          "detail": (result.detail or "")[:160]})
            for candidate in result.candidates or ():
                url = sanitize_url(getattr(candidate, "url", "") or "")
                if not url or not url.lower().startswith(("http://", "https://")):
                    continue
                rows.append(Candidate(adapter.name, url,
                                      doi=getattr(candidate, "doi", None) or doi,
                                      note=getattr(candidate, "note", "") or "l2_mirror",
                                      referer=getattr(candidate, "referer", None)))

        deduped: list = []
        seen: set = set()
        for candidate in rows:
            if candidate.url in seen:
                continue
            seen.add(candidate.url)
            deduped.append(candidate)
        return deduped, trail


# --------------------------------------------------------------------------- #
# 内置来源模块的惰性再导出（V2.3-T1 / PEP 562）
#
# 为什么不在文件顶部 `from .builtin_sources import ...`：那会形成
# `sources` → `builtin_sources.<mod>` → `sources` 的环。用模块级 `__getattr__`
# 惰性加载，两种导入顺序都成立：
#     from litman.acquisition.sources import EuropePMCSourceAdapter
#     from litman.acquisition.builtin_sources.europepmc import EuropePMCSourceAdapter
# --------------------------------------------------------------------------- #
_BUILTIN_EXPORTS = {
    "EuropePMCSourceAdapter": ("europepmc", "EuropePMCSourceAdapter"),
    "UnpaywallSourceAdapter": ("unpaywall", "UnpaywallSourceAdapter"),
    "OpenAireOAAdapter": ("openaire", "OpenAireOAAdapter"),
    "OpenAlexSourceAdapter": ("openalex", "OpenAlexSourceAdapter"),
    "SemanticScholarOAAdapter": ("semantic_scholar", "SemanticScholarOAAdapter"),
    "CoreOAAdapter": ("core_oa", "CoreOAAdapter"),
    "BhlOAAdapter": ("bhl", "BhlOAAdapter"),
    "OpenAlexContentAdapter": ("openalex_content", "OpenAlexContentAdapter"),
    "InternetArchiveOAAdapter": ("internet_archive", "InternetArchiveOAAdapter"),
    "WileyTDMAdapter": ("wiley_tdm", "WileyTDMAdapter"),
    "ElsevierTDMAdapter": ("elsevier_tdm", "ElsevierTDMAdapter"),
    "WILEY_TDM_TOKEN_ENVS": ("wiley_tdm", "WILEY_TDM_TOKEN_ENVS"),
    "WILEY_DOI_PREFIXES": ("wiley_tdm", "WILEY_DOI_PREFIXES"),
    "ELSEVIER_KEY_ENVS": ("elsevier_tdm", "ELSEVIER_KEY_ENVS"),
    "ELSEVIER_INSTTOKEN_ENVS": ("elsevier_tdm", "ELSEVIER_INSTTOKEN_ENVS"),
    "ELSEVIER_DOI_PREFIXES": ("elsevier_tdm", "ELSEVIER_DOI_PREFIXES"),
    "UNPAYWALL_EMAIL_ENV": ("unpaywall", "UNPAYWALL_EMAIL_ENV"),
    "unpaywall_email_from_env": ("unpaywall", "unpaywall_email_from_env"),
    "S2_KEY_ENV": ("semantic_scholar", "S2_KEY_ENV"),
    "OPENALEX_KEY_ENV": ("openalex", "OPENALEX_KEY_ENV"),
    "CORE_KEY_ENV": ("core_oa", "CORE_KEY_ENV"),
    "BHL_KEY_ENV": ("bhl", "BHL_KEY_ENV"),
}


#: 中文 L1 公开源的惰性再导出（Wave 36A）。适配器本体在
#: :mod:`litman.acquisition.cn_oa`，这里只在被显式取用时才导入——``sources`` 是
#: CLI 启动路径上的模块，不该为了两个中文源把检索解析链一并拉起。
_CN_EXPORTS = {
    "NcpssdAdapter": "NcpssdAdapter",
    "PubScholarAdapter": "PubScholarAdapter",
    "CN_SOURCE_NAMES": "CN_SOURCE_NAMES",
    "is_chinese_target": "is_chinese_target",
    "collect_cn_candidates": "collect_cn_candidates",
    "cn_sources_available": "cn_sources_available",
}


def __getattr__(name: str):
    target = _BUILTIN_EXPORTS.get(name)
    if target is not None:
        import importlib

        # 相对导入要相对**包**（litman.acquisition），不是本模块自身。
        package = __name__.rpartition(".")[0]
        module = importlib.import_module(".builtin_sources." + target[0], package)
        return getattr(module, target[1])
    cn_target = _CN_EXPORTS.get(name)
    if cn_target is not None:
        import importlib

        package = __name__.rpartition(".")[0]
        return getattr(importlib.import_module(".cn_oa", package), cn_target)
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def __dir__() -> list:
    return sorted(set(list(globals()) + list(_BUILTIN_EXPORTS) + list(_CN_EXPORTS)))
