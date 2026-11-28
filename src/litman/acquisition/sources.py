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
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from ..portable import PortableConfig, normalize_proxy_url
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

    def __init__(self, *, timeout: float = 10.0, proxy_url: str | None = None) -> None:
        self.timeout = timeout
        # 代理只用本进程的 opener 装配：不动系统代理、不关 TLS 校验。
        self.proxy_url = _normalize_proxy(proxy_url)
        self._opener = None
        if self.proxy_url:
            handler = urllib.request.ProxyHandler({"http": self.proxy_url,
                                                   "https": self.proxy_url})
            self._opener = urllib.request.build_opener(handler)

    def _send(self, request, timeout):
        if self._opener is not None:
            return self._opener.open(request, timeout=timeout)
        return urllib.request.urlopen(request, timeout=timeout)

    def open_stream(self, url: str, headers: dict | None = None):
        request = urllib.request.Request(
            url,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity", **(headers or {})})
        return self._send(request, self.timeout)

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
        try:
            with self.open_stream(url, {"Accept": "application/json",
                                        **(headers or {})}) as response:
                body = response.read(oa_discovery.MAX_BODY + 1)
                status = getattr(response, "status", 200)
                resp_headers = dict(response.headers.items())
        except urllib.error.HTTPError as exc:
            return oa_discovery.Response(origin, path, exc.code, dict(exc.headers or {}), b"",
                                         self.ticks(started), "HTTP_ERROR")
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


OPENALEX_KEY_ENV = "OPENALEX_API_KEY"


class OpenAlexSourceAdapter:
    name = "openalex"
    enabled = True

    def __init__(self, transport: HttpTransport, *, api_key: str | None = None) -> None:
        key = (api_key if api_key is not None
               else (os.environ.get(OPENALEX_KEY_ENV) or "")).strip()
        self.api_key = key
        # 有 Key 就给它配一个专用包装：只有这一个适配器的请求带 Authorization。
        self.transport = _HeaderTransport(transport, {"Authorization": "Bearer " + key}) \
            if key else transport

    def fetch(self, *, doi: str, target: str, batch_id: str, item_id: str) -> SourceResult:
        request = oa_discovery.Request(doi, target or "A", batch_id if len(batch_id) == 64 else "0" * 64,
                                       item_id, 1, oa_discovery.Budget())
        outcome = oa_discovery.discover(request, self.transport,
                                        clock=lambda: datetime.now(timezone.utc),
                                        cancelled=lambda: False)
        status = getattr(outcome, "http_status", None)
        if outcome.code == "DOI_MISMATCH":
            return SourceResult(self.name, "DOI_MISMATCH", [], "response DOI differs; no candidates",
                                http_status=status)
        if outcome.code != "CANDIDATES":
            return SourceResult(self.name, outcome.code, [],
                                "unexpected response body (status=%s)" % status,
                                http_status=status)
        rows = []
        for location in getattr(outcome, "locations", ()) or ():
            pdf_url = getattr(location, "pdf_url", None)
            landing = getattr(location, "landing_page_url", None)
            if pdf_url:
                rows.append(Candidate(self.name, sanitize_url(pdf_url), doi=doi, note="oa_pdf"))
            elif landing:
                rows.append(Candidate(self.name, sanitize_url(landing), doi=doi, note="oa_landing"))
        # Direct PDF links first: a landing page wastes a download attempt on HTML.
        rows.sort(key=lambda candidate: 0 if candidate.note == "oa_pdf" else 1)
        return SourceResult(self.name, "CANDIDATES" if rows else "NO_OA_CANDIDATE", rows,
                            work_id=getattr(outcome, "work_id", None),
                            title=getattr(outcome, "title", None),
                            year=getattr(outcome, "year", None))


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
# 合法 OA 多源（V2.1-T1）：Europe PMC / Unpaywall / Semantic Scholar
#
# 全部走**官方免费 API**，不绕付费墙、不登录取文。适配器只产出 URL 候选，
# 下载与双重校验仍由 M2/M3 负责：这里的职责边界是"多给几条合法线索"。
# --------------------------------------------------------------------------- #
_HTML_LANDING_SKIP = True

# 高风控出版商：能拿到 PDF 最好，但排在开放仓储后面（先易后难）。
PUBLISHER_HOSTS = (
    "onlinelibrary.wiley.com", "sciencedirect.com", "cell.com", "pnas.org",
    "springer.com", "nature.com", "tandfonline.com", "academic.oup.com",
)
OPEN_REPOSITORY_HOSTS = ("hal.science", "zenodo.org", "biorxiv.org", "plos.org",
                         "peerj.com", "mdpi.com", "europepmc.org", "ncbi.nlm.nih.gov",
                         "openaire.eu", "figshare.com", "datadryad.org")
# 子域名形态的机构库（eprints.soton.ac.uk / strathprints.strath.ac.uk …）：
# 用"主机名包含 token"判断，不能用后缀匹配。
OPEN_REPOSITORY_TOKENS = ("eprints", "strathprints", "research-repository", "ir.lib")
# 抓取型聚合站：能下就用，但排在真正的机构库之后（它们自己也常被 Cloudflare 拦）。
SECONDARY_HOSTS = ("core.ac.uk",)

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


def _with_url(candidate: Candidate, url: str, note: str) -> Candidate:
    try:
        return replace(candidate, url=url, note=note)
    except TypeError:  # 非 Candidate 类型的替身：退回最小重建
        return Candidate(getattr(candidate, "source", "unknown"), url,
                         doi=getattr(candidate, "doi", None), note=note)


def normalize_candidate_urls(candidates, *, drop_html_landing: bool = _HTML_LANDING_SKIP) -> list:
    """落地页 → PDF 直链；无法归一化的纯 HTML 落地页在多源聚合中直接丢弃。

    ``drop_html_landing=False`` 时保留原始行为（单源模式仍允许尝试落地页）。
    """
    normalized = []
    for candidate in candidates or ():
        url = sanitize_url(getattr(candidate, "url", "") or "")
        if not url:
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
    """0=开放仓储直链，1=机构库/其它开放源，2=聚合站与高风控出版商。"""
    note = (getattr(candidate, "note", "") or "").casefold()
    if note in ("pmc_pdf", "arxiv_pdf"):
        return 0
    host = _url_host(getattr(candidate, "url", "") or "")
    if _host_is(host, "europepmc.org") or _host_is(host, "arxiv.org"):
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
        """返回 ``(payload, error_code, http_status)``；成功时 ``error_code`` 为 None。"""
        try:
            response = self.transport.open_stream(
                url, {"Accept": "application/json", **(headers or {})})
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
                rows.append(Candidate(self.name, pmc_pdf_url(pmcid), doi=doi, note="pmc_pdf"))
                rows.append(Candidate(self.name, pmc_backup_pdf_url(pmcid), doi=doi,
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


S2_KEY_ENV = "DOFE_S2_KEY"


class SemanticScholarOAAdapter(_JsonSourceAdapter):
    """Semantic Scholar Graph API：openAccessPdf + PMC/arXiv 外部 ID。

    可选 ``DOFE_S2_KEY`` 只走请求头 ``x-api-key``：绝不入 URL、绝不入日志。
    """

    name = "semantic_scholar"
    default_base = "https://api.semanticscholar.org/graph/v1"

    def __init__(self, transport, *, base_url: str | None = None,
                 api_key: str | None = None, enabled: bool = True) -> None:
        self.api_key = str(api_key if api_key is not None
                           else (os.environ.get(S2_KEY_ENV) or "")).strip()
        super().__init__(transport, base_url=base_url, enabled=enabled)

    def fetch(self, *, doi: str, target: str = "A", batch_id: str | None = None,
              item_id: str = "0", **kwargs) -> SourceResult:
        if not doi:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "DOI 为空")
        url = "%s/paper/DOI:%s?fields=openAccessPdf,externalIds" % (
            self.base_url, urllib.parse.quote(doi, safe="/"))
        headers = {"x-api-key": self.api_key} if self.api_key else {}
        payload, error, status = self._get_json(url, headers=headers)
        if error:
            return SourceResult(self.name, error, [], "Semantic Scholar 请求失败",
                                http_status=status)

        record = payload or {}
        rows = []
        open_pdf = record.get("openAccessPdf") or {}
        if isinstance(open_pdf, dict):
            link = str(open_pdf.get("url") or "").strip()
            if link:
                direct, note = _normalize_one(link)
                rows.append(Candidate(self.name, sanitize_url(direct), doi=doi,
                                      note=note or "oa_pdf"))
        external = record.get("externalIds") or {}
        if isinstance(external, dict):
            pmcid = normalize_pmcid(external.get("PubMedCentral"))
            if pmcid:
                rows.append(Candidate(self.name, pmc_pdf_url(pmcid), doi=doi,
                                      note="pmc_pdf"))
                rows.append(Candidate(self.name, pmc_backup_pdf_url(pmcid), doi=doi,
                                      note="pmc_pdf"))
            arxiv_id = str(external.get("ArXiv") or "").strip()
            if arxiv_id:
                rows.append(Candidate(self.name, arxiv_pdf_url(arxiv_id), doi=doi,
                                      note="arxiv_pdf"))
        if not rows:
            return SourceResult(self.name, "NO_OA_CANDIDATE", [], "无开放获取 PDF")
        return SourceResult(self.name, "CANDIDATES", rows)


# --------------------------------------------------------------------------- #
# V2.2-T1 新增的合法绿 OA 源：OpenAIRE / CORE / BHL
#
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
                           else (os.environ.get(CORE_KEY_ENV) or "")).strip()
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
                           else (os.environ.get(BHL_KEY_ENV) or "")).strip()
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

    def collect_candidates(self, doi: str, *, target: str = "A", batch_id: str | None = None,
                           item_id: str = "0") -> tuple:
        """问遍所有已启用源，合并、归一化、排序后返回 ``(candidates, trail)``。

        单源出错/超时/限流只写进 trail，绝不中断其它源——这正是"多给几条合法
        线索"的意义。``run()`` / ``lookup()`` 的行为保持不变（首个可用源即返回）。
        """
        trail = []
        merged = []
        for adapter in self.order:
            if not getattr(adapter, "enabled", True):
                trail.append({"source": adapter.name, "code": "SKIPPED_DISABLED"})
                continue
            try:
                self._throttle()
                result = adapter.fetch(doi=doi, target=target,
                                       batch_id=batch_id or "0" * 64, item_id=item_id)
            except Exception as exc:  # noqa: BLE001 - 单源异常不得中断聚合
                trail.append({"source": adapter.name, "code": "SOURCE_ERROR",
                              "detail": type(exc).__name__})
                continue
            trail.append({"source": adapter.name, "code": result.code,
                          "skipped": result.skipped, "http_status": result.http_status,
                          "detail": (result.detail or "")[:160]})
            merged.extend(list(result.candidates or ()))
        return rank_candidates(normalize_candidate_urls(merged)), trail

    def _throttle(self) -> None:
        now = time.monotonic()
        wait = self.min_interval - (now - self._last_call)
        if wait > 0:
            self.sleep(wait)
        self._last_call = time.monotonic()
