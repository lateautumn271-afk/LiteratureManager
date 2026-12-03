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

from ..portable import PortableConfig, normalize_proxy_url
from ..keepalive import KeepAliveError, KeepAlivePool
from . import oa_discovery

# ``email`` 与 ``mailto`` 并列：Unpaywall 的礼貌邮箱是个人身份信息，绝不能出现在
# Candidate.url / 日志 / source_attempts 里。
SENSITIVE_PARAMS = ("api_key", "apikey", "token", "key", "auth", "signature", "mailto",
                    "email", "e-mail", "access_token", "password", "secret")
REDACTED = "REDACTED"
RETRYABLE_CODES = {"RATE_LIMITED", "SERVICE_UNAVAILABLE", "TIMEOUT", "TRANSPORT_ERROR"}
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

    def as_safe_dict(self) -> dict:
        return sanitize_mapping({
            "source": self.source, "url": self.url, "doi": self.doi,
            "etag": self.etag, "last_modified": self.last_modified,
            "size_bytes": self.size_bytes, "note": self.note,
        })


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


class SciHubPolicyStubAdapter:
    """Placeholder in the preference order; never enabled without explicit authorisation."""

    name = "scihub"
    enabled = False

    def fetch(self, **kwargs) -> SourceResult:
        return SourceResult(self.name, "BLOCKED_PERMISSION", [],
                            "disabled by policy: preference order is not authorisation", skipped=True)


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
OPEN_REPOSITORY_HOSTS = ("hal.science", "zenodo.org", "biorxiv.org", "plos.org",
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


def pmc_backup_pdf_url(pmcid: str) -> str:
    """PMC 站内备用直链：Europe PMC 渲染端点偶尔 403 时还有一条路。"""
    return "https://pmc.ncbi.nlm.nih.gov/articles/%s/pdf/" % normalize_pmcid(pmcid)


def arxiv_pdf_url(arxiv_id: str) -> str:
    return "https://arxiv.org/pdf/%s.pdf" % str(arxiv_id or "").strip().strip("/")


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

    return url, None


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
        if not (path.endswith(".pdf") or "/bitstream/" in path or "/download" in path):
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
# `ptpmcrender.fcgi?accid=PMC1234567&blobtype=pdf` 是 Europe PMC 的渲染端点，
# 实测频繁回 403 FORBIDDEN；它自带的 accid 同样能推出 NCBI 那条备用直链。
_EUROPEPMC_RENDER_RE = re.compile(r"ptpmcrender\.fcgi", re.I)
# `accid` 可能出现在查询串首位（此时前面没有 `?`，因为 urlsplit 已经把它剥掉了）。
_EUROPEPMC_ACCID_RE = re.compile(r"(?:^|[?&])accid=(?:PMC)?(\d+)", re.I)


def _europepmc_mirrors(candidates) -> list:
    """Europe PMC 的落地页 / 渲染端点补 PMC 站内直链候选。

    两条路径各自的问题：

    * ``/articles/pmcXXXX`` 落地页归一化不出 PDF 直链，v2.6 起补
      ``ptpmcrender.fcgi`` 渲染端点（``note="pmc_pdf"``，既有契约）；
    * ``ptpmcrender.fcgi`` 本身实测频繁回 ``403 FORBIDDEN``，所以两条路径都要再
      追加一条 ``pmc.ncbi.nlm.nih.gov`` 直链兜底（``note="pmc_pdf_backup"``，
      排在渲染端点之后，不影响既有 ``pmc_pdf`` 的排序与计数契约）。
    """
    mirrors, seen = [], set()

    def _append(candidate, url: str, note: str) -> None:
        key = url.casefold()
        if key in seen or key == str(getattr(candidate, "url", "") or "").casefold():
            return
        seen.add(key)
        mirrors.append(Candidate("pmc", url, doi=getattr(candidate, "doi", None), note=note))

    for candidate in candidates or ():
        url = sanitize_url(getattr(candidate, "url", "") or "")
        if not url:
            continue
        try:
            parts = urllib.parse.urlsplit(url)
        except ValueError:
            continue
        path = parts.path or ""
        digits = None
        match = _EUROPEPMC_ARTICLE_RE.search(path)
        if match:
            digits = match.group(1)
            _append(candidate, pmc_pdf_url("PMC" + digits), "pmc_pdf")
        elif _EUROPEPMC_RENDER_RE.search(path):
            accid = _EUROPEPMC_ACCID_RE.search(parts.query or "")
            if accid:
                digits = accid.group(1)
        if not digits:
            continue
        _append(candidate, pmc_backup_pdf_url("PMC" + digits), "pmc_pdf_backup")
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
        if (getattr(candidate, "note", "") or "") == "pmc_pdf_backup":
            # 我们自己构造的 NCBI 直链。`_normalize_one` 会把 ncbi 的 PMC 路径改回
            # `ptpmcrender.fcgi`——那正是会 403 的那条端点，改回去等于备用直链名存实亡。
            normalized.append(_with_url(candidate, url, "pmc_pdf_backup"))
            continue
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

        V2.7：7 个内置 JSON OA 源全部改走 ``transport.fetch_bytes``，从而共用同一条
        Keep-Alive 连接（此前每个源、每次请求都要重付一次冷 TLS 握手）。极简测试
        替身没有 ``fetch_bytes`` 时仍走 ``open_stream``，行为与旧版逐字节一致。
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
                 min_interval_seconds: float = 1.0, max_attempts: int = 2) -> None:
        by_name = {adapter.name: adapter for adapter in adapters}
        self.order = [by_name[name] for name in config.source_order if name in by_name]
        self.order += [a for a in adapters if a.name not in config.source_order]
        self.sleep = sleep
        self.min_interval = min_interval_seconds
        self.max_attempts = max_attempts
        self._last_call = 0.0

    def run(self, **kwargs) -> tuple:
        """Return (result, trail). Trail records every source and why it moved on."""
        trail = []
        for adapter in self.order:
            if not getattr(adapter, "enabled", True):
                trail.append({"source": adapter.name, "code": "SKIPPED_DISABLED"})
                continue
            self._throttle()
            attempt = 0
            while True:
                attempt += 1
                result = adapter.fetch(**kwargs)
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
    def _safe_fetch(adapter, kwargs: dict) -> tuple:
        """单个适配器的一次取候选：异常就地转成 ``(None, exc)``，绝不外溢。"""
        try:
            return adapter.fetch(**kwargs), None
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
        """
        skip = {str(name).casefold() for name in (skip_sources or ())}
        trail = []
        merged = []
        active = []
        for adapter in self.order:
            if not getattr(adapter, "enabled", True):
                trail.append({"source": adapter.name, "code": "SKIPPED_DISABLED"})
                continue
            if str(adapter.name).casefold() in skip:
                trail.append({"source": adapter.name, "code": "SKIPPED_PREFETCHED"})
                continue
            active.append(adapter)

        kwargs = {"doi": doi, "target": target,
                  "batch_id": batch_id or "0" * 64, "item_id": item_id}
        rows = self._fetch_all(active, kwargs)
        for adapter, (result, exc) in rows:
            if exc is not None or result is None:
                trail.append({"source": adapter.name, "code": "SOURCE_ERROR",
                              "detail": type(exc).__name__ if exc is not None else "None"})
                continue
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
    "UNPAYWALL_EMAIL_ENV": ("unpaywall", "UNPAYWALL_EMAIL_ENV"),
    "unpaywall_email_from_env": ("unpaywall", "unpaywall_email_from_env"),
    "S2_KEY_ENV": ("semantic_scholar", "S2_KEY_ENV"),
    "OPENALEX_KEY_ENV": ("openalex", "OPENALEX_KEY_ENV"),
    "CORE_KEY_ENV": ("core_oa", "CORE_KEY_ENV"),
    "BHL_KEY_ENV": ("bhl", "BHL_KEY_ENV"),
}


def __getattr__(name: str):
    target = _BUILTIN_EXPORTS.get(name)
    if target is None:
        raise AttributeError("module %r has no attribute %r" % (__name__, name))
    import importlib

    # 相对导入要相对**包**（litman.acquisition），不是本模块自身。
    package = __name__.rpartition(".")[0]
    module = importlib.import_module(".builtin_sources." + target[0], package)
    return getattr(module, target[1])


def __dir__() -> list:
    return sorted(set(list(globals()) + list(_BUILTIN_EXPORTS)))
