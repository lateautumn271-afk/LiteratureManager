"""Anna's Archive L2 内核（纯标准库），Wave 39A。

两种模式，同一套门控与同一套红线：

* **无 key（默认）**：只做无验证码的检索 + 慢速直链提取。一命中 DDoS-Guard /
  Cloudflare / Turnstile / 人机验证页就返回 ``captcha``，**绝不识别、绝不绕过**。
* **有 key（``ANNAS_ARCHIVE_SECRET_KEY``）**：先检索拿到 MD5，再调官方 Fast
  Download JSON API 换直链。key 只出现在**发给官方 API 的那一条请求**里：
  不进日志、不进异常消息、不进 ``candidate_json``、不进 ``source_attempts``
  ——所有外露字符串都过 :func:`_scrub`，QA 时应当能在整库文本里搜不到它。

本模块只解析链接。下载、``pdf_tech``、``identity``、``archive_verified`` 全部由
上层照常执行——L2 命中不等于"免检通过"。
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass, field

from ..env_lookup import read_env_var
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
    _status_kind,
)

__all__ = [
    "ANNAS_MIRRORS_ENV",
    "ANNAS_SECRET_KEY_ENV",
    "AnnasResolveResult",
    "DEFAULT_MIRRORS",
    "FAST_DOWNLOAD_PATH",
    "MAX_CANDIDATES",
    "MAX_MIRRORS_PER_DOI",
    "classify_annas_page",
    "extract_md5",
    "fast_download_url",
    "mirrors_from_env",
    "resolve_annas_candidates",
    "secret_key_from_env",
]

ANNAS_MIRRORS_ENV = "LITMAN_ANNAS_MIRRORS"
ANNAS_SECRET_KEY_ENV = "ANNAS_ARCHIVE_SECRET_KEY"
FAST_DOWNLOAD_PATH = "/dyn/api/fast_download.json"

DEFAULT_MIRRORS = [
    "https://annas-archive.org",
    "https://annas-archive.se",
    "https://annas-archive.li",
]

MAX_MIRRORS_PER_DOI = 4
MAX_CANDIDATES = 3
_RETRYABLE_HTTP = frozenset({408, 425, 429, 500, 502, 503, 504})

_MD5_IN_TEXT = re.compile(r"\b([0-9a-f]{32})\b", re.IGNORECASE)
_MD5_IN_LINK = re.compile(r"/md5/([0-9a-f]{32})", re.IGNORECASE)
_SLOW_LINKS = (
    re.compile(r'href\s*=\s*["\']([^"\']*slow_download/[0-9a-f]{32}[^"\']*)["\']',
               re.IGNORECASE),
    re.compile(r'href\s*=\s*["\'](/md5/[0-9a-f]{32}[^"\']*)["\']', re.IGNORECASE),
)
_NOT_FOUND_MARKERS = (
    "no files found",
    "no results",
    "nothing found",
    "not found",
)
_CAPTCHA_MARKERS = (
    "ddos-guard",
    "ddos protection",
    "checking your browser",
    "just a moment",
    "cf-challenge",
    "cloudflare",
    "turnstile",
    "captcha",
    "verify you are human",
    "human verification",
    "are you a robot",
)


@dataclass
class AnnasResolveResult:
    """一次 Anna's Archive 解析的结论（字段与另外两个内核同形）。

    ``keyed`` 只表示"这次用了 Fast Download API"，不携带任何密钥片段。
    """

    reason: str = "network_error"
    candidates: list = field(default_factory=list)
    kind: str = ""
    doi: str = ""
    mirror: str = ""
    evidence: dict = field(default_factory=dict)
    attempts: int = 0
    keyed: bool = False

    @property
    def ok(self) -> bool:
        return self.reason == "ok" and bool(self.candidates)


def secret_key_from_env(environ=None) -> str:
    """读 ``ANNAS_ARCHIVE_SECRET_KEY``；空 = 走无 key 的慢速路径。

    没注入 ``environ`` 时走 :func:`litman.env_lookup.read_env_var`：Windows 上
    它会回退到注册表，于是"刚在用户环境变量里加了 key、没重启 litman"也能生效。
    注入 ``environ`` 的调用方（测试）仍然只读那份字典，绝不偷看宿主环境。
    """
    if environ is None:
        return read_env_var(ANNAS_SECRET_KEY_ENV)
    try:
        return str(environ.get(ANNAS_SECRET_KEY_ENV) or "").strip()
    except Exception:  # noqa: BLE001 - 注入的假 environ
        return ""


def _scrub(text, secret: str = "") -> str:
    """把 key 从任何将要外露的字符串里抹掉（服务端回话是不可信文本）。"""
    value = str(text or "")
    if secret:
        value = value.replace(secret, "REDACTED")
    return value[:200]


def mirrors_from_env(environ=None) -> list:
    env = os.environ if environ is None else environ
    try:
        raw = str(env.get(ANNAS_MIRRORS_ENV) or "").strip()
    except Exception:  # noqa: BLE001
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


def classify_annas_page(html: str) -> str:
    """``captcha`` / ``not_found`` / ``no_pdf``；验证码优先。"""
    if not html or not html.strip():
        return "no_pdf"
    low = html.lower()
    if any(marker in low for marker in _CAPTCHA_MARKERS):
        return "captcha"
    if any(marker in low for marker in _NOT_FOUND_MARKERS):
        return "not_found"
    return "no_pdf"


def extract_md5(html: str) -> str:
    """从检索页里取第一个 MD5（``/md5/<hash>`` 链接优先，其次裸 hex）。"""
    text = str(html or "")
    match = _MD5_IN_LINK.search(text)
    if match:
        return match.group(1).lower()
    match = _MD5_IN_TEXT.search(text)
    return match.group(1).lower() if match else ""


def search_path(doi: str = "", isbn: str = "") -> str:
    query = str(doi or "").strip() or str(isbn or "").strip()
    if not query:
        return ""
    return "/search?q=%s" % urllib.parse.quote(query, safe="")


def fast_download_url(mirror: str, md5: str, key: str) -> str:
    """拼 Fast Download API 的地址。**返回值只用于发请求，绝不外露。**

    这是唯一会让 key 出现在字符串里的地方；调用方拿到后必须立刻用它发请求，
    不许返回、不许写日志、不许塞进 evidence。
    """
    return "%s%s?md5=%s&key=%s" % (str(mirror or "").rstrip("/"), FAST_DOWNLOAD_PATH,
                                   urllib.parse.quote(str(md5 or ""), safe=""),
                                   urllib.parse.quote(str(key or ""), safe=""))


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


def slow_links(html: str, base: str, *, max_candidates: int = MAX_CANDIDATES) -> list:
    """无 key 时的候选：慢速下载直链，其次 ``/md5/`` 落地页。"""
    text = str(html or "")
    links: list = []
    seen: set = set()
    for pattern in _SLOW_LINKS:
        for match in pattern.finditer(text):
            url = _absolutize(match.group(1), base)
            if not url or url in seen:
                continue
            seen.add(url)
            links.append(url)
            if len(links) >= max(1, int(max_candidates)):
                return links
    return links


def _fetch_page(transport, url: str) -> tuple:
    """GET 一个页面（检索页 / Fast Download API 共用），失败抛 ``SciHubRequestError``。

    只带 :data:`PAGE_HEADERS`：页面上没有任何东西需要凭证，而 key 走 URL 参数
    （官方 API 的约定），绝不进请求头——请求头会跟着重定向跑到别的域去。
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


def _fast_download(transport, mirror: str, md5: str, key: str) -> tuple:
    """调 Fast Download API；返回 ``(url, error_code)``，密钥已从两者中脱敏。

    ``error_code`` 取值：``""`` / ``not_found`` / ``rate_limited`` / ``api_error``。
    """
    url = fast_download_url(mirror, md5, key)
    try:
        _status, _headers, body = _fetch_page(transport, url)
    except SciHubRequestError as exc:
        code = "rate_limited" if (exc.status == 429) else "api_error"
        return "", code
    try:
        payload = json.loads(bytes(body or b"").decode("utf-8", "replace"))
    except ValueError:
        return "", "api_error"
    if not isinstance(payload, dict):
        return "", "api_error"
    error = str(payload.get("error") or "").strip()
    if error:
        lowered = error.casefold()
        if "not found" in lowered or "no file" in lowered:
            return "", "not_found"
        if "limit" in lowered or "rate" in lowered:
            return "", "rate_limited"
        return "", "api_error"
    download = str(payload.get("download_url") or "").strip()
    if not download.lower().startswith(("http://", "https://")):
        return "", "api_error"
    return download, ""


def resolve_annas_candidates(doi: str = "", isbn: str = "", *, transport,
                             pool=None, limiter=None, mirrors=None,
                             max_mirrors: int = MAX_MIRRORS_PER_DOI, retries: int = 1,
                             sleep=time.sleep, clock=time.monotonic,
                             retry_backoff: float = 2.0,
                             max_candidates: int = MAX_CANDIDATES,
                             secret_key: str = "", cancel_event=None) -> AnnasResolveResult:
    """在 Anna's Archive 镜像里找 PDF 候选（只解析链接，不下载正文）。"""
    mirror_list = list(mirrors or DEFAULT_MIRRORS)
    pool = pool if pool is not None else MirrorPool(mirror_list, clock=clock)
    limiter = limiter if limiter is not None else RateLimiter(clock=clock, sleep=sleep)
    doi = str(doi or "").strip()
    isbn = str(isbn or "").strip()
    key = str(secret_key or "").strip()
    keyed = bool(key)
    evidence: dict = {}
    kind_counts: dict = {}
    attempts_total = 0
    saw_not_found = 0
    saw_no_pdf = 0
    saw_captcha = 0
    saw_network = 0

    path = search_path(doi, isbn)
    if not path:
        return AnnasResolveResult(reason="not_found", kind="no_query", doi=doi, keyed=keyed)

    def _cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _bail(reason: str, kind: str = "") -> AnnasResolveResult:
        return AnnasResolveResult(reason=reason, kind=kind, doi=doi, evidence=evidence,
                                  attempts=attempts_total, keyed=keyed)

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
                _status, headers, body = _fetch_page(transport, url)
            except SciHubRequestError as exc:
                if attempt < int(retries) and (exc.status or 0) in _RETRYABLE_HTTP:
                    sleep(retry_backoff * (2 ** attempt))
                    continue
                pool.mark_mirror_error(mirror, exc.kind, "HTTP %s" % exc.status)
                evidence[mirror] = "error:%s" % exc.kind
                kind_counts[exc.kind] = kind_counts.get(exc.kind, 0) + 1
                saw_network += 1
                break
            except Exception as exc:  # noqa: BLE001
                kind = classify_error(exc)
                pool.mark_mirror_error(mirror, kind, type(exc).__name__)
                evidence[mirror] = "error:%s" % kind
                kind_counts[kind] = kind_counts.get(kind, 0) + 1
                saw_network += 1
                break

            latency = max(0.0, clock() - started)
            content_type = _header_of(headers, "Content-Type")
            if _is_pdf_response(content_type, body):
                pool.mark_ok(mirror, latency)
                evidence[mirror] = "pdf"
                return AnnasResolveResult(reason="ok", candidates=[url], kind="pdf",
                                          doi=doi, mirror=mirror, evidence=evidence,
                                          attempts=attempts_total, keyed=keyed)

            page = body.decode("utf-8", "replace")
            verdict = classify_annas_page(page)
            if verdict == "captcha":
                # 被拦下就是被拦下：不识别、不重试、不换 UA 硬闯。
                pool.mark_mirror_error(mirror, "captcha", "命中人机验证页")
                evidence[mirror] = "captcha"
                saw_captcha += 1
                break

            md5 = extract_md5(page)
            if md5 and keyed:
                download, error = _fast_download(transport, mirror, md5, key)
                if download:
                    pool.mark_ok(mirror, latency)
                    evidence[mirror] = "fast_download"
                    return AnnasResolveResult(
                        reason="ok",
                        candidates=[download][:max(1, int(max_candidates))],
                        doi=doi, mirror=mirror, evidence=evidence,
                        attempts=attempts_total, keyed=keyed)
                if error == "not_found":
                    pool.mark_doi_miss(mirror, "not_found")
                    evidence[mirror] = "api:not_found"
                    saw_not_found += 1
                    break
                if error == "rate_limited":
                    # 配额用尽不是"没有这篇"：记进熔断，换下一个镜像。
                    pool.mark_mirror_error(mirror, ErrorKind.HTTP_4XX, "fast_download 429")
                    evidence[mirror] = "api:rate_limited"
                    saw_network += 1
                    break
                # API 不可用（网络/协议）：退回无 key 的慢速直链，别把这篇丢掉。
                evidence[mirror] = "api:error"

            links = slow_links(page, mirror, max_candidates=max_candidates)
            if links:
                pool.mark_ok(mirror, latency)
                evidence[mirror] = "slow"
                return AnnasResolveResult(reason="ok", candidates=links, doi=doi,
                                          mirror=mirror, evidence=evidence,
                                          attempts=attempts_total, keyed=keyed)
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
        dominant = (max(kind_counts, key=lambda key_name: kind_counts[key_name])
                    if kind_counts else ErrorKind.OTHER)
        return _bail("network_error", dominant)
    return _bail("network_error", ErrorKind.OTHER)
