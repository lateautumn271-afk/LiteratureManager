"""Sci-Hub 镜像解析核心（L2 兜底专用，纯标准库、零第三方依赖）。

本模块从 ``SciHubDownloader v1.4.3`` 只移植**解析内核**：镜像池熔断、限速、
落地页 PDF 链接提取与打分、页面语义判定、错误分类。以下东西一律不搬，
``litman`` 已经有更完整的实现：

* ``oa.py`` / ``gui/`` / ``cli.py`` / ``naming.py`` / ``metadata.py``；
* 任何下载/落盘/续传逻辑（那是 :mod:`litman.acquisition.downloader` 的职责）；
* 任何自带 HTTP 会话。请求一律走 :class:`litman.acquisition.sources.HttpTransport`，
  也就是 ``ssl.create_default_context()`` 的默认校验级别——本模块不提供、也不接受
  任何"跳过证书校验"的开关。镜像证书过期/自签名只会被分类成 ``tls_cert`` 硬故障
  并熔断该镜像，然后换下一个健康镜像。

与 ADR-0005 的关系（三条不可协商的边界）：

1. **默认不参与**：本模块不读配置、不看开关，只提供纯函数与线程安全的数据结构；
   "是否允许发起请求"由 :class:`litman.acquisition.sources.LastResortShadowAdapter`
   的三重门控决定（开关开 + ``l1_exhausted=True`` + 有 transport）。
2. **不绕过人机验证**：命中验证码只会返回 ``captcha`` 结论并给该镜像记过，
   绝不尝试识别、绕过或自动提交。
3. **零凭证外发**：只用固定的桌面浏览器 UA 与 ``Accept``；调用方不会在本模块
   看到任何 API Key 参数，因为本模块根本不接受自定义鉴权头。
"""

from __future__ import annotations

import html as html_lib
import http.client
import os
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
from dataclasses import dataclass, field

__all__ = [
    "BROWSER_UA",
    "DEFAULT_MIRRORS",
    "ErrorKind",
    "HARD_FAULT_KINDS",
    "MAX_CANDIDATES",
    "MAX_MIRRORS_PER_DOI",
    "MirrorPool",
    "MirrorState",
    "RateLimiter",
    "SCIHUB_MIRRORS_ENV",
    "SciHubRequestError",
    "SciHubResolveResult",
    "classify_error",
    "classify_page",
    "extract_pdf_candidates",
    "extract_pdf_url",
    "mirrors_from_env",
    "resolve_scihub_candidates",
]

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
#: 只在 Sci-Hub L2 请求里使用的桌面 Chrome UA（L1 的 ``USER_AGENT`` 保持原样）。
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

#: L2 落地页请求头：只有 UA 与 Accept，没有任何鉴权头的位置。
PAGE_HEADERS = {
    "User-Agent": BROWSER_UA,
    "Accept": "text/html,application/xhtml+xml,*/*",
}

#: 镜像列表的环境变量名（逗号分隔）。为空时用 :data:`DEFAULT_MIRRORS`。
SCIHUB_MIRRORS_ENV = "SCIHUB_MIRRORS"

DEFAULT_MIRRORS = [
    "https://sci-hub.vg",
    "https://sci-hub.ee",
    "https://sci-hub.ren",
    "https://sci-hub.mk",
    "https://sci-hub.al",
    "https://sci-hub.se",
    "https://sci-hub.ru",
    "https://sci-hub.st",
    "https://sci-hub.shop",
    "https://sci-hub.wf",
    "https://sci-hub.love",
]

#: 落地页 HTML 的读取上限：Sci-Hub 落地页通常 20–60 KiB，512 KiB 足够且不失控。
PAGE_MAX_BYTES = 512 * 1024
PDF_MAGIC = b"%PDF"
MIN_VALID_BYTES = 4 * 1024

#: 单条 DOI 最多试探几个镜像（有熔断之后不需要很多）。
MAX_MIRRORS_PER_DOI = 5
#: 单条 DOI 最多返回几条候选（排序后的前 N 条）。
MAX_CANDIDATES = 3

RETRYABLE_HTTP = frozenset({408, 425, 429, 500, 502, 503, 504})

#: 基础冷却与上限（指数退避：90s → 180s → … → 600s）。
BASE_COOLDOWN = 90.0
MAX_COOLDOWN = 600.0


class ErrorKind:
    """失败类型常量。用字符串而非 Enum，方便直接写进 JSON 日志与遥测。"""

    DNS = "dns"
    TLS_CERT = "tls_cert"
    TLS = "tls"
    TIMEOUT = "timeout"
    CONN_REFUSED = "conn_refused"
    CONN_RESET = "conn_reset"
    REMOTE_CLOSED = "remote_closed"
    TRUNCATED = "truncated"
    HTTP_4XX = "http_4xx"
    HTTP_5XX = "http_5xx"
    REDIRECT_LOOP = "redirect_loop"
    BAD_URL = "bad_url"
    PROTOCOL = "protocol"
    OTHER = "other"


#: 这些故障说明「这个域名本身不可用」，一次就熔断（不靠阈值累积）。
HARD_FAULT_KINDS = frozenset({
    ErrorKind.DNS,
    ErrorKind.CONN_REFUSED,
    ErrorKind.TLS_CERT,
    ErrorKind.TLS,
    ErrorKind.CONN_RESET,
    ErrorKind.BAD_URL,
})

#: 值得用退避重试的瞬态故障。硬故障不重试——那只会白等一轮再熔断。
TRANSIENT_KINDS = frozenset({
    ErrorKind.TIMEOUT,
    ErrorKind.REMOTE_CLOSED,
    ErrorKind.TRUNCATED,
    ErrorKind.PROTOCOL,
    ErrorKind.OTHER,
})


class SciHubRequestError(Exception):
    """本模块内部的统一失败信号：``kind`` 决定补救动作。"""

    def __init__(self, kind: str, detail: str = "", *, status: int | None = None,
                 retry_after: float | None = None) -> None:
        super().__init__("%s: %s" % (kind, detail) if detail else kind)
        self.kind = kind
        self.detail = detail
        self.status = status
        self.retry_after = retry_after


# --------------------------------------------------------------------------- #
# 镜像列表解析
# --------------------------------------------------------------------------- #
def _normalize_mirror(value: str) -> str:
    """把一个镜像地址归一成 ``scheme://host[:port][/path]``；非法返回空串。

    拒绝：非 http(s) 协议、带用户名/口令的 URL（明文凭证）、主机名为空。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parts = urllib.parse.urlsplit(text)
    except ValueError:
        return ""
    if parts.scheme.casefold() not in ("http", "https"):
        return ""
    if not parts.hostname:
        return ""
    if parts.username or parts.password:
        # 明文凭证既不该进日志，也不该出现在候选 URL 里。
        return ""
    netloc = parts.netloc.rsplit("@", 1)[-1]
    path = parts.path.rstrip("/")
    return "%s://%s%s" % (parts.scheme.casefold(), netloc, path)


def mirrors_from_env(environ=None) -> list:
    """解析 ``SCIHUB_MIRRORS``（逗号分隔）；为空/全非法时退回 :data:`DEFAULT_MIRRORS`。

    这里只做"能不能拿来用"的过滤，不判断镜像是否存活——存活由 :class:`MirrorPool`
    在运行时用熔断与半开探测决定。
    """
    source = os.environ if environ is None else environ
    raw = str((source or {}).get(SCIHUB_MIRRORS_ENV, "") or "")
    mirrors: list = []
    seen: set = set()
    for chunk in raw.replace(";", ",").split(","):
        normalized = _normalize_mirror(chunk)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        mirrors.append(normalized)
    return mirrors or list(DEFAULT_MIRRORS)


# --------------------------------------------------------------------------- #
# 错误分类
# --------------------------------------------------------------------------- #
def _status_kind(status: int | None) -> str:
    try:
        code = int(status or 0)
    except (TypeError, ValueError):
        return ErrorKind.OTHER
    if 400 <= code < 500:
        return ErrorKind.HTTP_4XX
    if 500 <= code < 600:
        return ErrorKind.HTTP_5XX
    return ErrorKind.OTHER


def classify_error(exc) -> str:
    """把底层异常映射成 ``dns / tls_cert / tls / timeout / conn_refused /
    conn_reset / http_4xx / http_5xx / other`` 之一。"""
    if isinstance(exc, SciHubRequestError):
        return exc.kind
    if isinstance(exc, ssl.SSLCertVerificationError):
        return ErrorKind.TLS_CERT
    if isinstance(exc, ssl.CertificateError):
        return ErrorKind.TLS_CERT
    if isinstance(exc, ssl.SSLError):
        return ErrorKind.TLS
    if isinstance(exc, socket.gaierror):
        return ErrorKind.DNS
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return ErrorKind.TIMEOUT
    if isinstance(exc, http.client.IncompleteRead):
        return ErrorKind.TRUNCATED
    if isinstance(exc, http.client.RemoteDisconnected):
        return ErrorKind.REMOTE_CLOSED
    if isinstance(exc, ConnectionRefusedError):
        return ErrorKind.CONN_REFUSED
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return ErrorKind.CONN_RESET
    if isinstance(exc, urllib.error.HTTPError):
        return _status_kind(getattr(exc, "code", None))
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, BaseException) and reason is not exc:
            return classify_error(reason)
        return ErrorKind.OTHER
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in (61, 111, 10061):
        return ErrorKind.CONN_REFUSED
    if isinstance(exc, http.client.HTTPException):
        return ErrorKind.PROTOCOL
    if isinstance(exc, ValueError):
        return ErrorKind.BAD_URL
    # ``KeepAlivePool`` 的终态错误（重定向超限 / 非 http(s)）：按名字识别，
    # 避免为了一个字符串把 keepalive 整个模块拖进导入图。
    name = type(exc).__name__
    if name == "KeepAliveError":
        detail = str(exc)
        if "重定向" in detail or "redirect" in detail.casefold():
            return ErrorKind.REDIRECT_LOOP
        return ErrorKind.BAD_URL
    return ErrorKind.OTHER


def _retry_after_of(headers) -> float | None:
    """解析 ``Retry-After``（秒数或 HTTP-date）。"""
    if not headers:
        return None
    raw = ""
    try:
        for key, value in (headers.items() if hasattr(headers, "items") else []):
            if str(key).casefold() == "retry-after":
                raw = str(value)
                break
    except (TypeError, ValueError):
        return None
    if not raw:
        return None
    text = raw.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        parsed = parsedate_to_datetime(text)
        if parsed is None:
            return None
        return max(0.0, parsed.timestamp() - time.time())
    except (TypeError, ValueError, OverflowError):
        return None


def _header_of(headers, name: str) -> str:
    if not headers:
        return ""
    try:
        for key, value in (headers.items() if hasattr(headers, "items") else []):
            if str(key).casefold() == name.casefold():
                return str(value or "")
    except (TypeError, ValueError):
        return ""
    return ""


# --------------------------------------------------------------------------- #
# 镜像池：熔断 + 单飞半开探测
# --------------------------------------------------------------------------- #
@dataclass
class MirrorState:
    """单个镜像的运行期健康度。"""

    url: str
    failures: int = 0
    hard_failures: int = 0
    successes: int = 0
    tripped: int = 0                 # 累计熔断次数，用于指数冷却
    open_until: float = 0.0          # 冷却截止时间（clock 口径）
    half_open: bool = False          # 冷却结束后是否处于试探态
    probe_inflight: bool = False     # 半开探测是否已被某个线程占用
    last_kind: str = ""
    last_detail: str = ""
    last_latency: float = 0.0
    latencies: list = field(default_factory=list)

    def is_open(self, now: float) -> bool:
        return self.open_until > now

    def avg_latency(self) -> float:
        if not self.latencies:
            return 0.0
        return sum(self.latencies) / len(self.latencies)


class MirrorPool:
    """带熔断与半开探测的镜像池。线程安全。

    ``clock`` 可注入（默认 :func:`time.monotonic`），离线单测因此能在零等待下
    验证冷却窗口、半开单飞与指数退避。
    """

    def __init__(self, mirrors=None, last_good: str | None = None, *,
                 failure_threshold: int = 2, base_cooldown: float = BASE_COOLDOWN,
                 max_cooldown: float = MAX_COOLDOWN, clock=time.monotonic) -> None:
        self.mirrors = list(mirrors or DEFAULT_MIRRORS)
        self._last_good = last_good
        self.failure_threshold = max(1, int(failure_threshold))
        self.base_cooldown = float(base_cooldown)
        self.max_cooldown = float(max_cooldown)
        self._clock = clock
        self._states = {mirror: MirrorState(url=mirror) for mirror in self.mirrors}
        self._lock = threading.Lock()

    # ── 排序 ──────────────────────────────────────────────────────────────
    def order(self) -> list:
        """全部镜像的偏好顺序：健康在前、上次成功者最新、失败少、延迟低。"""
        now = self._clock()
        with self._lock:
            def key(mirror):
                state = self._states[mirror]
                healthy = 0 if not state.is_open(now) else 2
                preferred = 0 if mirror == self._last_good else 1
                return (healthy, preferred, state.failures, state.avg_latency())

            return sorted(self.mirrors, key=key)

    def healthy(self) -> list:
        """当前不在冷却期的镜像。"""
        now = self._clock()
        with self._lock:
            return [m for m in self.mirrors if not self._states[m].is_open(now)]

    def attempt_order(self) -> list:
        """真正用于遍历的顺序：健康镜像优先；全在冷却时按最早解冻排序。"""
        now = self._clock()
        with self._lock:
            live = [m for m in self.mirrors if not self._states[m].is_open(now)]
            if live:
                live.sort(key=lambda m: (0 if m == self._last_good else 1,
                                         self._states[m].failures,
                                         self._states[m].avg_latency()))
                return live
            return sorted(self.mirrors, key=lambda m: self._states[m].open_until)

    # ── 半开探测闸门 ──────────────────────────────────────────────────────
    def allow(self, mirror: str) -> bool:
        """是否允许此刻向该镜像发请求。

        * 冷却未到期：拒绝；
        * 冷却刚到期（半开）：**只放一个线程**进去试探，其余线程当它仍不可用；
        * 结果由 ``mark_ok`` / ``mark_mirror_error`` / ``mark_doi_miss`` 收敛并放闸。
        """
        now = self._clock()
        with self._lock:
            state = self._states.get(mirror)
            if state is None:
                return True
            if state.is_open(now):
                return False
            if not state.tripped:
                return True
            if state.probe_inflight:
                return False
            state.half_open = True
            state.probe_inflight = True
            return True

    # ── 结果回写 ──────────────────────────────────────────────────────────
    def mark_ok(self, mirror: str, latency: float = 0.0) -> None:
        with self._lock:
            state = self._states.setdefault(mirror, MirrorState(url=mirror))
            state.successes += 1
            state.failures = 0
            state.hard_failures = 0
            state.tripped = 0
            state.open_until = 0.0
            state.half_open = False
            state.probe_inflight = False
            state.last_latency = latency
            if latency > 0:
                state.latencies.append(latency)
                if len(state.latencies) > 20:
                    del state.latencies[:-20]
            self._last_good = mirror

    def mark_mirror_error(self, mirror: str, kind: str, detail: str = "") -> None:
        """镜像级故障：计入健康度，可能触发熔断（指数冷却）。"""
        with self._lock:
            state = self._states.setdefault(mirror, MirrorState(url=mirror))
            state.failures += 1
            state.last_kind = kind
            state.last_detail = detail
            state.half_open = False
            state.probe_inflight = False
            hard = kind in HARD_FAULT_KINDS
            if hard:
                state.hard_failures += 1
            if hard or state.failures >= self.failure_threshold:
                state.tripped += 1
                cooldown = min(self.base_cooldown * (2 ** (state.tripped - 1)),
                               self.max_cooldown)
                state.open_until = self._clock() + cooldown

    def mark_doi_miss(self, mirror: str, kind: str, detail: str = "") -> None:
        """单篇结果（查无此文 / 页面无 PDF）：只记诊断信息，不动健康度。

        但它同样意味着「这次探测正常返回了」，所以必须放掉半开闸门，否则该镜像
        会被永久锁在试探态。
        """
        with self._lock:
            state = self._states.setdefault(mirror, MirrorState(url=mirror))
            state.last_kind = kind
            state.last_detail = detail
            state.half_open = False
            state.probe_inflight = False

    # ── 查询 ──────────────────────────────────────────────────────────────
    def last_good(self):
        with self._lock:
            return self._last_good

    @property
    def ordered(self) -> list:
        return self.order()

    def snapshot(self) -> list:
        """给诊断报告用的快照（``open_until`` 折算成剩余冷却秒数）。"""
        now = self._clock()
        with self._lock:
            rows = []
            for mirror in self.mirrors:
                state = self._states[mirror]
                copy = MirrorState(**{**state.__dict__, "latencies": list(state.latencies)})
                copy.open_until = max(0.0, state.open_until - now)
                rows.append(copy)
            return rows


# --------------------------------------------------------------------------- #
# 限速
# --------------------------------------------------------------------------- #
class RateLimiter:
    """按镜像维度的最小请求间隔。

    锁内只占时间片，``sleep`` 在锁外执行——不同镜像之间互不阻塞。``clock`` 与
    ``sleep`` 均可注入，离线单测零等待。
    """

    def __init__(self, interval: float = 1.0, jitter: float = 0.15, *,
                 clock=time.monotonic, sleep=time.sleep) -> None:
        self.interval = max(0.0, float(interval))
        self.jitter = max(0.0, float(jitter))
        self._clock = clock
        self._sleep = sleep
        self._next: dict = {}
        self._lock = threading.Lock()

    def wait(self, key: str) -> None:
        if self.interval <= 0:
            return
        with self._lock:
            now = self._clock()
            start = max(now, self._next.get(key, 0.0))
            self._next[key] = start + self.interval + random.uniform(0, self.jitter)
        delay = start - self._clock()
        if delay > 0:
            self._sleep(delay)


# --------------------------------------------------------------------------- #
# 链接提取与打分
# --------------------------------------------------------------------------- #
_IFRAME = re.compile(
    r'<(?:iframe|embed|object)\b[^>]*?\bsrc\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_JS_HREF = re.compile(
    r'(?:document\.location|window\.location|location(?:\.href)?)\s*(?:\.href)?\s*=\s*'
    r'["\']([^"\']+)["\']', re.IGNORECASE)
_ANCHOR = re.compile(r'<a\b[^>]*?\bhref\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)
_QUOTED_DOWNLOADS = re.compile(r'["\']([^"\']*?/downloads/[^"\']+)["\']', re.IGNORECASE)
_QUOTED_PDF = re.compile(r'["\'](https?://[^"\']+?\.pdf[^"\']*)["\']', re.IGNORECASE)
_BARE_PDF = re.compile(r'https?://[^"\'\s<>]+\.pdf[^"\'\s<>]*', re.IGNORECASE)

_AD_HOSTS = (
    "doubleclick", "googlesyndication", "google-analytics", "googleadservices",
    "googletagmanager", "gstatic.com", "addthis", "sharethis", "disqus",
    "recaptcha", "gravatar.com", "facebook.com/plugins", "platform.twitter.com",
    "/cdn-cgi/",
)
_BAD_SUFFIX = (
    ".css", ".js", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico",
    ".woff", ".woff2", ".ttf", ".eot", ".map",
)


def _sanitize(url: str) -> str:
    """脱敏：复用 litman 自己的 ``sanitize_url``（敏感查询参数一律剥掉）。

    延迟导入是为了避免 ``sources`` ↔ ``shadow_scihub`` 的模块级循环依赖。
    """
    try:
        from .sources import sanitize_url
    except Exception:  # noqa: BLE001 - 独立导入本模块时退化为原样返回
        return str(url or "")
    return sanitize_url(str(url or ""))


def _absolutize(url: str, base: str) -> str:
    """相对 / 协议相对 / 绝对 URL 统一成绝对形式。"""
    if url.startswith("//"):
        return "https:" + url
    if url.startswith("/"):
        return base.rstrip("/") + url
    if url.startswith(("http://", "https://")):
        return url
    if "://" in url:
        return url
    return base.rstrip("/") + "/" + url.lstrip("/")


def _score_link(url: str) -> int:
    """给候选链接打分；0 分表示直接丢弃。

    真实的 Sci-Hub 下载地址一定落在 ``/downloads/`` 下或以 ``.pdf`` 结尾；
    页面上其余 iframe / a[href] 基本是广告位、查看器或分享按钮。
    """
    low = url.lower()
    if any(bad in low for bad in _AD_HOSTS):
        return 0
    if "captcha" in low or "challenge" in low or "login" in low:
        return 0
    try:
        path = urllib.parse.urlsplit(url).path.lower()
    except ValueError:
        return 0
    if not path or path == "/":
        return 0
    if any(path.endswith(bad) for bad in _BAD_SUFFIX):
        return 0
    if "/downloads/" in path or path.startswith("/downloads"):
        return 6
    if path.endswith(".pdf"):
        return 5
    if ".pdf" in path:
        return 3
    return 0


#: "点一下就下载"的冗余查询参数。同一个 PDF 常同时以两种形态出现在页面上：
#: ``<iframe src=".../x.pdf">`` 与 ``onclick="location.href='.../x.pdf?download=true'"``。
#: 它们指向**同一份字节**，却会被当成两条候选——第一条校验失败后，第二条再下一次
#: （Wave 32A 实测：镜像被判定为 ``?download=true`` 那一版重下，重复消耗配额）。
_REDUNDANT_DOWNLOAD_PARAMS = frozenset({"download", "dl", "download_file", "downloadfile"})
_REDUNDANT_TRUE_VALUES = frozenset({"", "1", "true", "yes", "on"})


def _download_query_pairs(url: str) -> list:
    """返回 URL 查询串里的 ``(key, value)`` 列表；解析失败返回空表。"""
    try:
        query = urllib.parse.urlsplit(url).query
        return urllib.parse.parse_qsl(query, keep_blank_values=True)
    except ValueError:
        return []


def _is_redundant_download(url: str) -> bool:
    """该 URL 是否只是靠一个"下载一下"的冗余参数与干净地址区分。"""
    for key, value in _download_query_pairs(url):
        if (str(key).casefold() in _REDUNDANT_DOWNLOAD_PARAMS
                and str(value).casefold() in _REDUNDANT_TRUE_VALUES):
            return True
    return False


def _dedupe_key(url: str) -> str:
    """候选去重键：剥掉片段与冗余下载参数，其余查询参数原样保留。

    只剥 :data:`_REDUNDANT_DOWNLOAD_PARAMS`，不笼统丢弃整段查询串——像
    ``?page=2`` / ``?id=`` 这类参数确实可能指向不同的字节。
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url.split("#")[0]
    kept = [(key, value) for key, value in urllib.parse.parse_qsl(
        parts.query, keep_blank_values=True)
        if not (str(key).casefold() in _REDUNDANT_DOWNLOAD_PARAMS
                and str(value).casefold() in _REDUNDANT_TRUE_VALUES)]
    return urllib.parse.urlunsplit((
        parts.scheme.casefold(), parts.netloc.casefold(), parts.path,
        urllib.parse.urlencode(kept), "",
    ))


def extract_pdf_candidates(html: str, base: str) -> list:
    """从页面中按可信度排序返回 PDF 候选链接。

    六条提取规则按权重从高到低：``iframe/embed/object`` > JS ``location`` >
    ``a[href]`` > 引号里的 ``/downloads/`` > 引号里的 ``.pdf`` > 裸 ``.pdf``。
    广告域、静态资源后缀、captcha/challenge/login 与非 http(s) 一律丢弃；
    产出的每个 URL 都过 :func:`sanitize_url` 并去重。

    去重口径见 :func:`_dedupe_key`：同一个 PDF 的 ``?download=true`` 变体与干净地址
    是**一条**候选，且保留干净的那条（冗余参数对字节没有影响，却会让下游把同一份
    PDF 下载两遍）。
    """
    scored: list = []

    def add(raw: str, weight: int) -> None:
        if not raw:
            return
        url = html_lib.unescape(raw).strip().strip("\"'")
        if not url or url.startswith(("#", "data:", "javascript:", "mailto:",
                                      "about:", "tel:")):
            return
        # JS/JSON 转义斜杠必须先还原成普通斜杠。实测 ``sci-hub.vg`` 的下载按钮是
        # ``onclick="location.href='https:\/\/sci.bban.top\/pdf\/...'"``：不还原的话
        # :func:`_absolutize` 认不出它是绝对 URL（串里没有 ``://``，只有 ``:\/\/``），
        # 会把它整段拼到镜像根后面，产出一个既打不开也不可下载的坏地址。
        url = url.replace("\\/", "/")
        url = _absolutize(url, base)
        if not url.lower().startswith(("http://", "https://")):
            return
        if _score_link(url) <= 0:
            return
        # 片段（``#view=FitH`` 之类）对字节没有任何影响，落地页上却遍地都是，
        # 必须和冗余下载参数一起在去重键里剥掉。
        clean = _sanitize(url).split("#")[0]
        key = _dedupe_key(clean)
        if not key:
            return
        scored.append((_score_link(url) + weight, -len(scored), key, clean))

    for match in _IFRAME.finditer(html or ""):
        add(match.group(1), 1)
    for match in _JS_HREF.finditer(html or ""):
        add(match.group(1), 0)
    for match in _ANCHOR.finditer(html or ""):
        add(match.group(1), 0)
    for match in _QUOTED_DOWNLOADS.finditer(html or ""):
        add(match.group(1), -1)
    for match in _QUOTED_PDF.finditer(html or ""):
        add(match.group(1), -1)
    for match in _BARE_PDF.finditer(html or ""):
        add(match.group(0), -2)

    # 同一份 PDF 的多个入口只留一条，且优先留没有冗余下载参数的那条。重排在
    # ``add`` 之后做，因为干净地址可能比 ``?download=true`` 变体更晚出现
    # （iframe 规则在 JS 规则之前，但真实页面顺序并不保证）。
    picked: dict = {}
    for score, index, key, url in scored:
        current = picked.get(key)
        if current is None:
            picked[key] = (score, index, url)
            continue
        # 只在"现在留下的是带冗余参数的那条、新来的是干净地址"时替换——
        # 反过来（干净地址先到、带参数的后来）必须拒绝后来者。
        if _is_redundant_download(current[2]) and not _is_redundant_download(url):
            picked[key] = (score, index, url)
    survivors = sorted(picked.values(), key=lambda row: (-row[0], row[1]))
    return [url for _score, _index, url in survivors]


def extract_pdf_url(html: str, base: str):
    """从页面找出最可信的 PDF 链接（兼容只想要一条的调用方）。"""
    candidates = extract_pdf_candidates(html, base)
    return candidates[0] if candidates else None


# --------------------------------------------------------------------------- #
# 页面语义判定
# --------------------------------------------------------------------------- #
_NOT_FOUND_MARKERS = (
    "article not found",
    "article not available",
    "no article found",
    "not found in the database",
    "статья не найдена",
    "не найдена",
    "does not contain",
    "doesn't contain",
)
_CAPTCHA_MARKERS = (
    "captcha",
    "please prove you are human",
    "checking your browser",
    "just a moment",
    "cf-challenge",
    "are you a robot",
    "ddos protection",
    # 实测两份镜像的验证页标题：``sci-hub.vg`` 用英文全称，``sci-hub.ru`` 用俄语。
    # 少了这两条，验证页会被归成 ``no_pdf``（NO_CANDIDATE），"被拦下"就伪装成了
    # "这篇没有 PDF"——用户既看不到真实原因，镜像也会被当成健康的继续用。
    "verification - sci-hub",
    "проверка на робота",
    "ddos-guard",
    "verify you are human",
    "human verification",
)


def classify_page(html: str) -> str:
    """判定落地页属于哪一类：``captcha`` / ``not_found`` / ``no_pdf``。

    验证码优先于"未收录"：一个被 Cloudflare 拦下的页面里什么都可能写到，
    这时下"库里没有这篇"的结论是错的。
    """
    if not html or not html.strip():
        return "no_pdf"
    low = html.lower()
    if any(marker in low for marker in _CAPTCHA_MARKERS):
        return "captcha"
    if any(marker in low for marker in _NOT_FOUND_MARKERS):
        return "not_found"
    return "no_pdf"


def _is_pdf_response(content_type: str, body: bytes) -> bool:
    """响应本身就是 PDF？``Content-Type`` 或前 1024 字节的 ``%PDF`` 皆可。"""
    if "application/pdf" in (content_type or "").casefold():
        return True
    return PDF_MAGIC in bytes(body or b"")[:1024]


# --------------------------------------------------------------------------- #
# 解析结果与主流程
# --------------------------------------------------------------------------- #
@dataclass
class SciHubResolveResult:
    """一次 L2 解析的结论。

    ``reason`` 取值：``ok`` / ``not_found`` / ``no_pdf`` / ``captcha`` /
    ``network_error``；``kind`` 在 ``network_error`` 时是主导错误类型。
    """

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


def _fetch_page(transport, url: str) -> tuple:
    """GET 一个落地页，返回 ``(status, headers, body)``；失败抛 :class:`SciHubRequestError`。

    只附加 :data:`PAGE_HEADERS`（UA + Accept），**绝不**携带任何 API Key。
    """
    try:
        status, headers, body = transport.fetch_bytes(
            url, headers=PAGE_HEADERS, max_bytes=PAGE_MAX_BYTES)
    except SciHubRequestError:
        raise
    except urllib.error.HTTPError as exc:
        raise SciHubRequestError(_status_kind(getattr(exc, "code", None)),
                                 "HTTP %s" % getattr(exc, "code", ""),
                                 status=getattr(exc, "code", None),
                                 retry_after=_retry_after_of(getattr(exc, "headers", None)))
    except Exception as exc:  # noqa: BLE001 - 统一交给 classify_error 归一
        kind = classify_error(exc)
        raise SciHubRequestError(kind, "%s: %s" % (type(exc).__name__, exc)) from exc
    status = int(status or 0)
    if status >= 400:
        raise SciHubRequestError(_status_kind(status), "HTTP %d" % status, status=status,
                                 retry_after=_retry_after_of(headers))
    return status, dict(headers or {}), bytes(body or b"")


def _sleep_retry(exc: SciHubRequestError, attempt: int, backoff: float, sleep) -> None:
    """退避重试：``Retry-After`` 优先，其次 2^n 指数退避。"""
    delay = backoff * (2 ** attempt)
    if exc.retry_after is not None:
        delay = max(delay, min(float(exc.retry_after), 120.0))
    if delay > 0:
        sleep(delay)


def _retryable(exc: SciHubRequestError) -> bool:
    if exc.status is not None:
        return int(exc.status) in RETRYABLE_HTTP
    return exc.kind in TRANSIENT_KINDS


def _doi_path(doi: str) -> str:
    """DOI → 镜像路径片段。保留 ``/`` 与常见 DOI 合法字符，其余百分号编码。"""
    return urllib.parse.quote(str(doi or "").strip().lstrip("/"),
                              safe="/?&=%:;+@!$,*'()~[]")


def resolve_scihub_candidates(doi: str, *, transport, pool=None, limiter=None,
                             mirrors=None, max_mirrors: int = MAX_MIRRORS_PER_DOI,
                             retries: int = 1, sleep=time.sleep,
                             clock=time.monotonic, retry_backoff: float = 2.0,
                             max_candidates: int = MAX_CANDIDATES,
                             cancel_event=None) -> SciHubResolveResult:
    """在镜像中寻找 PDF 候选（只解析链接，不下载正文）。

    与 v1.4.3 一致的三条语义：

    * 用 ``pool.attempt_order()`` 遍历，冷却中的镜像直接跳过（这才是"平时不卡"的来源）；
    * 把「这篇没收录」与「这个域名挂了」分开：前者立即收工，后者计入熔断；
    * 结论按信息量投票：``not_found > no_pdf > captcha > network_error``。

    与 v1.4.3 的两点差别：请求走 litman 的 ``transport``（默认 TLS 校验级别），
    且响应若是 PDF 本体就直接把该 URL 作为候选返回。
    """
    mirror_list = list(mirrors or DEFAULT_MIRRORS)
    pool = pool if pool is not None else MirrorPool(mirror_list, clock=clock)
    limiter = limiter if limiter is not None else RateLimiter(clock=clock, sleep=sleep)
    doi = str(doi or "").strip()

    evidence: dict = {}
    kind_counts: dict = {}
    attempts_total = 0
    saw_not_found = 0
    saw_no_pdf = 0
    saw_captcha = 0
    saw_network = 0

    order = pool.attempt_order()
    if max_mirrors and max_mirrors > 0:
        order = order[:max(1, int(max_mirrors))]
    doi_path = _doi_path(doi)

    def _cancelled() -> bool:
        return bool(cancel_event is not None and cancel_event.is_set())

    def _bail(reason: str, kind: str = "") -> SciHubResolveResult:
        return SciHubResolveResult(reason=reason, kind=kind, doi=doi, evidence=evidence,
                                   attempts=attempts_total)

    for mirror in order:
        if _cancelled():
            return _bail("cancelled", ErrorKind.OTHER)
        # 冷却中 / 半开已被别的线程占住 -> 直接跳过。
        if not pool.allow(mirror):
            evidence[mirror] = "cooldown"
            continue

        for attempt in range(max(0, int(retries)) + 1):
            if _cancelled():
                return _bail("cancelled", ErrorKind.OTHER)
            attempts_total += 1
            limiter.wait(mirror)
            url = "%s/%s" % (mirror.rstrip("/"), doi_path)
            started = clock()
            try:
                _status, headers, body = _fetch_page(transport, url)
            except SciHubRequestError as exc:
                if attempt < retries and _retryable(exc):
                    _sleep_retry(exc, attempt, retry_backoff, sleep)
                    continue
                pool.mark_mirror_error(mirror, exc.kind, exc.detail)
                evidence[mirror] = "error:%s" % exc.kind
                kind_counts[exc.kind] = kind_counts.get(exc.kind, 0) + 1
                saw_network += 1
                break
            except Exception as exc:  # noqa: BLE001 - 兜底，绝不外溢到调用方
                kind = classify_error(exc)
                if attempt < retries and kind in TRANSIENT_KINDS:
                    sleep(retry_backoff * (2 ** attempt))
                    continue
                pool.mark_mirror_error(mirror, kind, str(exc))
                evidence[mirror] = "error:%s" % kind
                kind_counts[kind] = kind_counts.get(kind, 0) + 1
                saw_network += 1
                break

            latency = max(0.0, clock() - started)
            content_type = _header_of(headers, "Content-Type")

            # 镜像直接把 PDF 端上来：这个 URL 本身就是最短路径的候选。
            if _is_pdf_response(content_type, body):
                pool.mark_ok(mirror, latency)
                evidence[mirror] = "pdf"
                return SciHubResolveResult(reason="ok", candidates=[_sanitize(url)],
                                           kind="pdf", doi=doi, mirror=mirror,
                                           evidence=evidence, attempts=attempts_total)

            page = body.decode("utf-8", "replace")
            candidates = extract_pdf_candidates(page, mirror)
            if candidates:
                pool.mark_ok(mirror, latency)
                evidence[mirror] = "ok"
                return SciHubResolveResult(
                    reason="ok", candidates=candidates[:max(1, int(max_candidates))],
                    doi=doi, mirror=mirror, evidence=evidence, attempts=attempts_total)

            verdict = classify_page(page)
            if verdict == "captcha":
                # 命中人机验证：记镜像过、立即停手——绝不尝试识别或绕过。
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

        # 「这篇没收录」是镜像站数据库层面的答案，换域名也一样，立即收工。
        if saw_not_found:
            return _bail("not_found", "not_found")

    if saw_no_pdf:
        return _bail("no_pdf", "html_page")
    if saw_captcha:
        return _bail("captcha", "captcha")
    if saw_network:
        dominant = max(kind_counts, key=lambda key: kind_counts[key]) if kind_counts \
            else ErrorKind.OTHER
        return _bail("network_error", dominant)
    return _bail("network_error", ErrorKind.OTHER)
