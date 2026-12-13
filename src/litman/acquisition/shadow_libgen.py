"""LibGen L2 内核（纯标准库），Wave 39A。

与 :mod:`litman.acquisition.shadow_scihub` 完全同一套纪律，只是"页面长什么样"
不同：

* **只解析链接，不越权**：本模块只从镜像页面里提取 PDF 直链；真正的下载、校验、
  归档仍走 ``StreamDownloader`` + ``validate_candidate``；
* **不绕过验证码**：命中 Cloudflare / DDoS-Guard / 人机验证立刻返回
  ``CAPTCHA_REQUIRED``，绝不识别、绝不重试绕过；
* **不放宽 TLS**：请求走调用方给的 ``transport``（默认证书校验级别）；证书故障
  按 ``tls_cert`` 计入熔断，该镜像直接进冷却；
* **零凭证**：页面请求只带浏览器 UA + Accept，任何 Key / Token / Cookie 都不带。

镜像列表可用 ``LITMAN_LIBGEN_MIRRORS``（逗号分隔）覆写；默认池见
:data:`DEFAULT_MIRRORS`。LibGen 的 scimag（论文 DOI）与图书（ISBN）是两套索引，
这里各走各的检索页。
"""

from __future__ import annotations

import re
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass, field

from .shadow_scihub import (
    ErrorKind,
    MirrorPool,
    PAGE_HEADERS,
    PAGE_MAX_BYTES,
    RateLimiter,
    SciHubRequestError,
    classify_error,
    _header_of,
    _is_pdf_response,
    _sanitize,
    _status_kind,
)

__all__ = [
    "DEFAULT_MIRRORS",
    "LIBGEN_MIRRORS_ENV",
    "LibgenResolveResult",
    "MAX_CANDIDATES",
    "MAX_MIRRORS_PER_DOI",
    "mirrors_from_env",
    "resolve_libgen_candidates",
]

#: 镜像列表的环境变量名（逗号分隔）。为空时用 :data:`DEFAULT_MIRRORS`。
LIBGEN_MIRRORS_ENV = "LITMAN_LIBGEN_MIRRORS"

#: 默认镜像池。只放"社区长期在维护"的几个域名；具体哪个活着由熔断池决定，
#: 不靠这里挑——挑错了只会让每次解析都先撞一次死站。
DEFAULT_MIRRORS = [
    "https://libgen.is",
    "https://libgen.rs",
    "https://libgen.st",
    "https://libgen.li",
    "https://libgen.gs",
    "https://libgen.vg",
    "https://libgen.la",
]

MAX_MIRRORS_PER_DOI = 5
MAX_CANDIDATES = 3
#: 值得退避重试的 HTTP 码（与 ``shadow_scihub.RETRYABLE_HTTP`` 同一套）。
_RETRYABLE_HTTP = frozenset({408, 425, 429, 500, 502, 503, 504})

#: 32 位小写十六进制 = LibGen 的 MD5 主键。``scimag`` 与图书索引共用这个键。
_MD5 = re.compile(r"\b([0-9a-f]{32})\b", re.IGNORECASE)
#: 直链形态：``get.php?md5=`` 是真下载，``ads.php`` / ``/main/`` 是落地页。
_DIRECT_PATTERNS = (
    re.compile(r'href\s*=\s*["\']([^"\']*get\.php\?md5=[0-9a-f]{32}[^"\']*)["\']', re.I),
    re.compile(r'href\s*=\s*["\']([^"\']*(?:ads\.php|/main/)[^"\']*)["\']', re.I),
)
_NOT_FOUND_MARKERS = (
    "no results",
    "not found",
    "search criteria",
    "nothing found",
    "0 files found",
)
#: 反爬/人机验证标记。命中这些就停手，绝不尝试绕过。
_CAPTCHA_MARKERS = (
    "ddos-guard",
    "ddos protection",
    "checking your browser",
    "just a moment",
    "cf-challenge",
    "cloudflare",
    "captcha",
    "are you a robot",
    "verify you are human",
    "human verification",
    "turnstile",
)


@dataclass
class LibgenResolveResult:
    """一次 LibGen 解析的结论（字段与 ``SciHubResolveResult`` 同形）。"""

    reason: str = "network_error"
    candidates: list = field(default_factory=list)
    kind: str = ""
    doi: str = ""
    mirror: str = ""
    evidence: dict = field(default_factory=dict)
    attempts: int = 0

    @property
    def ok(self) -> bool:
        return self.reason == "ok" and bool(self.candidates)


def mirrors_from_env(environ=None) -> list:
    """``LITMAN_LIBGEN_MIRRORS`` → 镜像列表；空/畸形时退回默认池。"""
    import os

    env = os.environ if environ is None else environ
    try:
        raw = str(env.get(LIBGEN_MIRRORS_ENV) or "").strip()
    except Exception:  # noqa: BLE001 - 注入的假 environ
        raw = ""
    if not raw:
        return list(DEFAULT_MIRRORS)
    mirrors = []
    for chunk in raw.split(","):
        text = chunk.strip().rstrip("/")
        if not text:
            continue
        parts = urllib.parse.urlsplit(text)
        if parts.scheme.casefold() not in ("http", "https") or not parts.hostname:
            continue
        if parts.username or parts.password:
            continue
        if text not in mirrors:
            mirrors.append(text)
    return mirrors or list(DEFAULT_MIRRORS)


def classify_libgen_page(html: str) -> str:
    """``captcha`` / ``not_found`` / ``no_pdf``；验证码优先于"没收录"。"""
    if not html or not html.strip():
        return "no_pdf"
    low = html.lower()
    if any(marker in low for marker in _CAPTCHA_MARKERS):
        return "captcha"
    if any(marker in low for marker in _NOT_FOUND_MARKERS):
        return "not_found"
    return "no_pdf"


def search_path(doi: str = "", isbn: str = "") -> str:
    """检索路径：论文走 ``scimag``，图书走 ``search.php``。两者都不给就返回空串。"""
    doi = str(doi or "").strip()
    if doi:
        return "/scimag/?q=%s" % urllib.parse.quote(doi, safe="")
    isbn = str(isbn or "").strip()
    if isbn:
        return "/search.php?req=%s" % urllib.parse.quote(isbn, safe="")
    return ""


def extract_direct_links(html: str, base: str, *, max_candidates: int = MAX_CANDIDATES) -> list:
    """从检索页里挑出直链：``get.php?md5=`` 优先，其次落地页，最后才是裸 MD5。

    排序刻意如此——``get.php`` 是"点一下就开始下"，落地页还要再解析一层，而裸
    MD5 只是"这个页面上确实有一份文件"的证据。
    """
    text = str(html or "")
    scored: list = []
    seen: set = set()
    for rank, pattern in enumerate(_DIRECT_PATTERNS):
        for match in pattern.finditer(text):
            url = _absolutize(match.group(1), base)
            if not url or url in seen:
                continue
            seen.add(url)
            scored.append((rank, len(scored), url))
    for match in _MD5.finditer(text):
        url = "%s/get.php?md5=%s" % (base.rstrip("/"), match.group(1).lower())
        if url in seen:
            continue
        seen.add(url)
        scored.append((2, len(scored), url))
    scored.sort()
    links = [url for _rank, _order, url in scored]
    return links[:max(1, int(max_candidates))]


def _absolutize(url: str, base: str) -> str:
    text = str(url or "").strip()
    if not text or text.startswith(("javascript:", "mailto:", "#")):
        return ""
    if text.startswith("//"):
        return "https:" + text
    if text.startswith("/"):
        return "%s%s" % (str(base or "").rstrip("/"), text)
    if text.lower().startswith(("http://", "https://")):
        return text
    return ""


def resolve_libgen_candidates(doi: str = "", isbn: str = "", *, transport,
                              pool=None, limiter=None, mirrors=None,
                              max_mirrors: int = MAX_MIRRORS_PER_DOI, retries: int = 1,
                              sleep=time.sleep, clock=time.monotonic,
                              retry_backoff: float = 2.0,
                              max_candidates: int = MAX_CANDIDATES,
                              cancel_event=None) -> LibgenResolveResult:
    """在 LibGen 镜像里找 PDF 候选（只解析链接，不下载正文）。

    结论按信息量投票：``not_found > no_pdf > captcha > network_error``——与 Sci-Hub
    内核同一个取舍：被拦下不是"这篇不存在"，两者必须区分。
    """
    mirror_list = list(mirrors or DEFAULT_MIRRORS)
    pool = pool if pool is not None else MirrorPool(mirror_list, clock=clock)
    limiter = limiter if limiter is not None else RateLimiter(clock=clock, sleep=sleep)
    doi = str(doi or "").strip()
    isbn = str(isbn or "").strip()
    evidence: dict = {}
    kind_counts: dict = {}
    attempts_total = 0
    saw_not_found = 0
    saw_no_pdf = 0
    saw_captcha = 0
    saw_network = 0

    path = search_path(doi, isbn)
    if not path:
        return LibgenResolveResult(reason="not_found", kind="no_query", doi=doi)

    def _cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _bail(reason: str, kind: str = "") -> LibgenResolveResult:
        return LibgenResolveResult(reason=reason, kind=kind, doi=doi, evidence=evidence,
                                   attempts=attempts_total)

    order = pool.attempt_order()
    if max_mirrors and max_mirrors > 0:
        order = order[:max(1, int(max_mirrors))]

    for mirror in order:
        if _cancelled():
            return _bail("cancelled", ErrorKind.OTHER)
        if not pool.allow(mirror):
            evidence[mirror] = "cooldown"
            continue
        for attempt in range(max(0, int(retries)) + 1):
            if _cancelled():
                return _bail("cancelled", ErrorKind.OTHER)
            attempts_total += 1
            limiter.wait(mirror)
            url = "%s%s" % (mirror.rstrip("/"), path)
            started = clock()
            try:
                status, headers, body = _fetch_page(transport, url)
            except SciHubRequestError as exc:
                if attempt < int(retries) and (exc.status or 0) in _RETRYABLE_HTTP:
                    sleep(retry_backoff * (2 ** attempt))
                    continue
                pool.mark_mirror_error(mirror, exc.kind, exc.detail)
                evidence[mirror] = "error:%s" % exc.kind
                kind_counts[exc.kind] = kind_counts.get(exc.kind, 0) + 1
                saw_network += 1
                break
            except Exception as exc:  # noqa: BLE001 - 兜底，绝不外溢
                kind = classify_error(exc)
                pool.mark_mirror_error(mirror, kind, str(exc))
                evidence[mirror] = "error:%s" % kind
                kind_counts[kind] = kind_counts.get(kind, 0) + 1
                saw_network += 1
                break

            latency = max(0.0, clock() - started)
            content_type = _header_of(headers, "Content-Type")
            if _is_pdf_response(content_type, body):
                pool.mark_ok(mirror, latency)
                evidence[mirror] = "pdf"
                return LibgenResolveResult(reason="ok", candidates=[_sanitize(url)],
                                           kind="pdf", doi=doi, mirror=mirror,
                                           evidence=evidence, attempts=attempts_total)
            page = body.decode("utf-8", "replace")
            links = extract_direct_links(page, mirror, max_candidates=max_candidates)
            verdict = classify_libgen_page(page)
            if links and verdict != "captcha":
                pool.mark_ok(mirror, latency)
                evidence[mirror] = "ok"
                return LibgenResolveResult(reason="ok",
                                           candidates=[_sanitize(link) for link in links],
                                           doi=doi, mirror=mirror, evidence=evidence,
                                           attempts=attempts_total)
            if verdict == "captcha":
                pool.mark_mirror_error(mirror, "captcha", "命中人机验证页")
                evidence[mirror] = "captcha"
                saw_captcha += 1
                break
            if verdict == "not_found":
                pool.mark_doi_miss(mirror, "not_found")
                evidence[mirror] = "not_found"
                saw_not_found += 1
                break
            pool.mark_doi_miss(mirror, "no_pdf")
            evidence[mirror] = "no_pdf"
            saw_no_pdf += 1
            break
        if saw_not_found:
            return _bail("not_found", "not_found")

    if saw_no_pdf:
        return _bail("no_pdf", "html_page")
    if saw_captcha:
        return _bail("captcha", "captcha")
    if saw_network:
        dominant = (max(kind_counts, key=lambda key: kind_counts[key])
                    if kind_counts else ErrorKind.OTHER)
        return _bail("network_error", dominant)
    return _bail("network_error", ErrorKind.OTHER)


def _fetch_page(transport, url: str) -> tuple:
    """GET 一张检索页，返回 ``(status, headers, body)``；失败抛 ``SciHubRequestError``。

    只带 :data:`PAGE_HEADERS`（浏览器 UA + Accept）——LibGen 页面不需要任何凭证，
    带上去只会白送。
    """
    try:
        status, headers, body = transport.fetch_bytes(
            url, headers=PAGE_HEADERS, max_bytes=PAGE_MAX_BYTES)
    except SciHubRequestError:
        raise
    except urllib.error.HTTPError as exc:
        raise SciHubRequestError(_status_kind(getattr(exc, "code", None)),
                                 "HTTP %s" % getattr(exc, "code", ""),
                                 status=getattr(exc, "code", None)) from None
    except Exception as exc:  # noqa: BLE001
        kind = classify_error(exc)
        raise SciHubRequestError(kind, "%s: %s" % (type(exc).__name__, exc)) from exc
    status = int(status or 0)
    if status >= 400:
        raise SciHubRequestError(_status_kind(status), "HTTP %d" % status, status=status)
    return status, dict(headers or {}), bytes(body or b"")
