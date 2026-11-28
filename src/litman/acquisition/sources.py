"""Source adapters, ordering, rate limiting and URL sanitisation (§6.2 / §6.6).

Default order is a *preference*, not an authorisation. A source that is not
explicitly enabled is reported as skipped and never contacted.
"""

from __future__ import annotations

import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..portable import PortableConfig, normalize_proxy_url
from . import oa_discovery

SENSITIVE_PARAMS = ("api_key", "apikey", "token", "key", "auth", "signature", "mailto",
                    "access_token", "password", "secret")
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

    def get(self, origin, path, request, cancelled):
        """oa_discovery transport protocol (used by OpenAlexSourceAdapter)."""
        if cancelled():
            raise RuntimeError("cancelled")
        started = time.monotonic()
        url = origin.rstrip("/") + path
        try:
            with self.open_stream(url, {"Accept": "application/json"}) as response:
                body = response.read(oa_discovery.MAX_BODY + 1)
                status = getattr(response, "status", 200)
                headers = dict(response.headers.items())
        except urllib.error.HTTPError as exc:
            return oa_discovery.Response(origin, path, exc.code, dict(exc.headers or {}), b"",
                                         self.ticks(started), "HTTP_ERROR")
        except (urllib.error.URLError, OSError) as exc:
            return oa_discovery.Response(origin, path, None, {}, b"",
                                         self.ticks(started), type(exc).__name__)
        return oa_discovery.Response(origin, path, status, headers, body, self.ticks(started))


class OpenAlexSourceAdapter:
    name = "openalex"
    enabled = True

    def __init__(self, transport: HttpTransport) -> None:
        self.transport = transport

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

    def _throttle(self) -> None:
        now = time.monotonic()
        wait = self.min_interval - (now - self._last_call)
        if wait > 0:
            self.sleep(wait)
        self._last_call = time.monotonic()
