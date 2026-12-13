"""Streaming PDF download with honest resume (§6.6) and crash-safe intent anchors.

Guarantees:
    * bytes stream to a managed ``temp/`` slot; SHA-256 is computed while writing;
    * resume only when the server proves entity identity (206 + unchanged ETag /
      Last-Modified) — otherwise the slot is truncated and re-downloaded;
    * a completed download stops at ``DOWNLOADED``. ``SUCCESS`` belongs to M3/M4;
    * every attempt is recorded in ``source_attempts`` with a sanitised URL.
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from ..keepalive import SENSITIVE_REDIRECT_HEADERS, KeepAliveError, KeepAlivePool
from ..portable import (LAST_RESORT_SOURCES, PROTECTED_DOWNLOAD_SOURCES,
                        PortableConfig, effective_downloaders)
from .external_downloaders import ExternalDownloadError, delegate_to_external
from .shadow_scihub import BROWSER_UA
from .sources import USER_AGENT, sanitize_url
from .temp_workspace import TempBudgetExceeded, TempWorkspace

CHUNK = 64 * 1024
OP_PREFIX = "j%d-i%d-"
#: 下载通道的三种取值（写进 ``source_attempts`` 的 ``detail``，供前端展示）。
#: ``external:<id>`` 由外部下载器驱动，其余两种都是内置下载器。
CHANNEL_SINGLE = "builtin_single"
CHANNEL_SEGMENTED = "builtin_segmented"
# OpenAlex 官方全文托管：只对这个域名附加 Bearer 鉴权头（绝不发给第三方站点）。
OPENALEX_CONTENT_HOSTS = ("content.openalex.org",)
# 与 builtin_sources.openalex 里的常量同名同义；这里独立写一份，避免下载器为了
# 一个字符串去触发整个 builtin_sources 包的导入。
OPENALEX_KEY_ENV = "OPENALEX_API_KEY"
# V2.9 机构 TDM：凭证只发给这两个 API 域，且按域做礼貌限速。
WILEY_TDM_HOSTS = ("api.wiley.com",)
ELSEVIER_TDM_HOSTS = ("api.elsevier.com",)
WILEY_TDM_TOKEN_ENVS = ("WILEY_TDM_TOKEN", "WILEY_TDM_CLIENT_TOKEN", "TDM_API_TOKEN")
ELSEVIER_KEY_ENVS = ("ELSEVIER_API_KEY", "ELSEVIER_KEY")
ELSEVIER_INSTTOKEN_ENVS = ("ELSEVIER_INSTTOKEN", "ELSEVIER_INST_TOKEN")
# Wiley 官方 ``tdm-client`` 推荐限速：**10s/篇**。个人 Token 的硬上限是
# 「每 10 分钟最多 60 次」的**持续窗口**（= 6 篇/分），官方客户端强制最低 5s、
# 推荐 10s。实网实测单篇 1s 就拿得到全文，但拿速度换封禁不值得——按 10s 排队时，
# 十篇连下仍然是稳的（600s 窗口内 60 篇）。
WILEY_TDM_MIN_INTERVAL = 10.0
# Elsevier 建议 <= 4 req/s。
ELSEVIER_TDM_MIN_INTERVAL = 0.25
# 校园网直连（Springer / Nature）：请求打的是学校出口 IP，宁可慢。1.5s/篇对
# 「几十篇待补齐」是分钟级，但能保证不把整个机构的访问配额一次用光。
CAMPUS_DIRECT_HOSTS = ("link.springer.com", "www.nature.com")
CAMPUS_DIRECT_MIN_INTERVAL = 1.5
# 落地页轻提取的大小上限（只读，不落盘）。
PEEK_LIMIT = 256 * 1024
RESUMABLE_INTERRUPTIONS = {"TRANSFER_INTERRUPTED"}

# 明确是网页/纯文本的响应头：直接判 HTML_NOT_PDF，不写一个字节。
HTML_CONTENT_TYPES = {"text/html", "application/xhtml+xml", "text/plain"}
# V2.9：Elsevier 的"XML TDM 合同"会回 XML，Elsevier/Wiley 的错误体常是 JSON。
# 它们都不是 PDF，必须在落盘前拦下（0 字节、清空槽），否则会一路带到校验阶段
# 变成看不懂的 INVALID_PDF。
NON_PDF_CONTENT_TYPES = {"application/xml", "text/xml", "application/json"}
_REJECT_CONTENT_TYPES = frozenset(HTML_CONTENT_TYPES | NON_PDF_CONTENT_TYPES)
# 首块正文的网页特征：Elsevier/Wiley 风控页、HAL 落地页都以这些开头。
HTML_PREFIXES = (b"<!doctype", b"<html", b"<?xml")


def _first_env(names) -> str:
    """按优先级取第一个非空环境变量；全空返回空串。"""
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def _host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").casefold()
    except ValueError:
        return ""


def _host_tuple(value, default) -> tuple:
    hosts = default if value is None else value
    return tuple(str(host).strip().casefold() for host in hosts or () if str(host).strip())


def _bounded(value, low: int, high: int) -> int:
    """把注入的数值收敛到合法区间；坏值退回下限（配置层已经在写入时严格校验）。"""
    if isinstance(value, bool):
        return low
    try:
        number = int(value)
    except (TypeError, ValueError):
        return low
    return max(low, min(high, number))


def _accept_ranges(value) -> bool:
    """服务端是否声明 ``Accept-Ranges: bytes``（大小写与多余空格都容忍）。"""
    text = str(value or "").strip().casefold()
    return text == "bytes" or text.startswith("bytes")


_CONTENT_RANGE_TOTAL = re.compile(r"/\s*(\d+)\s*$")


def _content_range_total(value):
    """``Content-Range: bytes 0-0/12345`` → ``12345``；``*`` 或畸形值返回 ``None``。"""
    match = _CONTENT_RANGE_TOTAL.search(str(value or ""))
    if not match:
        return None
    try:
        total = int(match.group(1))
    except (TypeError, ValueError):
        return None
    return total if total > 0 else None


def _split_range(total: int, segments: int) -> list:
    """把 ``[0, total)`` 均匀切成不超过 ``segments`` 段，返回 ``[(start, end)]`` 闭区间。

    最后一段吸收余数：``total=10, segments=4`` → 3 段，每段 3 字节 + 1 字节余数
    落在末段，绝不出现"长度为 0 的段"（那会换来一个必然失败的空请求）。
    """
    count = max(1, min(int(segments), max(1, int(total))))
    while count > 1 and total // count < 1:
        count -= 1
    size, remainder = divmod(int(total), count)
    parts: list = []
    cursor = 0
    for index in range(count):
        length = size + (remainder if index == count - 1 else 0)
        if length <= 0:
            break
        parts.append((cursor, cursor + length - 1))
        cursor += length
    return parts


def _is_shadow_source(source) -> bool:
    """该请求是否发往 L2 影子库镜像（决定要不要换浏览器 UA / 补 Referer）。"""
    return str(source or "").strip().casefold() in {
        str(name).strip().casefold() for name in LAST_RESORT_SOURCES}


def _same_origin_referer(url: str) -> str:
    """同源根地址的 ``Referer``：Sci-Hub 镜像下 ``/downloads/*.pdf`` 常校验它。"""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme.casefold() not in ("http", "https") or not parts.netloc:
        return ""
    if parts.username or parts.password:
        return ""
    return "%s://%s/" % (parts.scheme.casefold(), parts.netloc)


def _clean_referer(value) -> str:
    """校验并脱敏一个**外部传入**的 ``Referer``；不合规一律返回空串。

    只接受"能当 Referer 用"的 http(s) 地址：有 scheme、有主机、不含用户名/口令。
    查询串先过 :func:`sanitize_url`（敏感参数整条剥掉）——镜像落地页的查询串
    没有任何理由跟着请求头外发。

    返回空串时调用方必须回退到 :func:`_same_origin_referer`：宁可少一个头，
    也不能把一个来路不明的 ``Referer`` 塞进请求。
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        safe = sanitize_url(text)
        parts = urlsplit(safe)
    except ValueError:
        return ""
    if parts.scheme.casefold() not in ("http", "https") or not parts.hostname:
        return ""
    if parts.username or parts.password:
        return ""
    return safe


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """urllib 回退路径上的跨主机重定向守卫。

    机构 TDM 的 302 常跳到外部 PDF 存储域。``urllib`` 默认会把原请求头原封不动
    带到新地址——那等于把机构凭证交给第三方域。这里在跨主机时删掉
    :data:`SENSITIVE_REDIRECT_HEADERS`（``urllib`` 把 header 名做了 capitalize，
    所以必须按 casefold 比较）。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is None:
            return None
        try:
            old_host = _host_of(getattr(req, "full_url", "") or "")
            new_host = _host_of(newurl)
        except ValueError:
            return new
        if not old_host or old_host == new_host:
            return new
        for store in (getattr(new, "headers", None),
                      getattr(new, "unredirected_hdrs", None)):
            if not isinstance(store, dict):
                continue
            for name in [key for key in list(store)
                         if str(key).casefold() in SENSITIVE_REDIRECT_HEADERS]:
                del store[name]
        return new


def _looks_like_html(chunk: bytes) -> bool:
    head = bytes(chunk or b"").lstrip()[:16].lower()
    return any(head.startswith(prefix) for prefix in HTML_PREFIXES)


class DownloadError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__("%s: %s" % (code, detail) if detail else code)
        self.code = code
        self.detail = detail


@dataclass
class DownloadOutcome:
    ok: bool
    code: str
    path: str | None = None
    sha256: str | None = None
    bytes_written: int = 0
    resumed: bool = False
    reason: str = ""
    http_status: int | None = None
    #: 这次字节到底由谁搬进来的（Wave 39A）。默认值就是既有单流通道，因此所有
    #: 旧调用方的构造函数式调用逐字节不变。
    channel: str = CHANNEL_SINGLE


class StreamDownloader:
    def __init__(self, workspace: TempWorkspace, db, config: PortableConfig, *,
                 transport=None, sleep=time.sleep,
                 openalex_content_hosts=None, wiley_tdm_hosts=None,
                 elsevier_tdm_hosts=None, host_min_intervals=None,
                 segments=None, segment_min_mb=None, external_entry=None) -> None:
        self.workspace = workspace
        self.db = db
        self.config = config
        self.transport = transport
        self.sleep = sleep
        self._paused = False
        self._stopped = False
        self._in_flight = 0
        # 只有这些域名会拿到 OpenAlex 的 Bearer 头；测试可注入 127.0.0.1 覆盖。
        self._openalex_content_hosts = _host_tuple(openalex_content_hosts,
                                                   OPENALEX_CONTENT_HOSTS)
        # V2.9：机构 TDM 域既决定"给谁发凭证"，也决定"对谁限速"。
        self._wiley_tdm_hosts = _host_tuple(wiley_tdm_hosts, WILEY_TDM_HOSTS)
        self._elsevier_tdm_hosts = _host_tuple(elsevier_tdm_hosts, ELSEVIER_TDM_HOSTS)
        intervals: dict[str, float] = {}
        for host in self._wiley_tdm_hosts:
            intervals[host] = WILEY_TDM_MIN_INTERVAL
        for host in self._elsevier_tdm_hosts:
            intervals[host] = ELSEVIER_TDM_MIN_INTERVAL
        for host in CAMPUS_DIRECT_HOSTS:
            intervals[host] = CAMPUS_DIRECT_MIN_INTERVAL
        for host, seconds in (host_min_intervals or {}).items():
            intervals[str(host).strip().casefold()] = float(seconds)
        self._host_min_intervals = intervals
        # 按域预约下一个可用发送时刻：锁只保护字典读写，sleep 与网络 IO 都在锁外。
        self._pace_lock = threading.Lock()
        self._next_send_at: dict[str, float] = {}
        # Q11：共享代理只作用于本下载器的 opener。transport 已注入时由它自己负责；
        # 不提供 proxy_url 就沿用系统默认（含系统代理 / Mihomo TUN），
        # TLS 校验保持默认级别，绝不改成 unverified。
        self.proxy_url = getattr(config, "proxy_url", None) if transport is None else None
        self._opener = None
        self._safe_opener = None
        if self.proxy_url:
            handler = urllib.request.ProxyHandler({"http": self.proxy_url,
                                                   "https": self.proxy_url})
            # 代理 opener 也要守卫重定向：机构凭证不能跟着 302 跑到别的主机。
            self._opener = urllib.request.build_opener(handler, _SafeRedirectHandler())
        # 记住"默认 opener"：只有它才允许接管到 Keep-Alive 池。测试/外部把
        # ``_opener`` 换成假 opener 时，行为必须与旧版逐字节一致。
        self._default_opener = self._opener
        # PDF 流同样吃冷 TLS 握手的亏（每条候选 8–9s）。transport 已注入时由它自己
        # 负责连接复用，这里不再叠一层池。
        self._keepalive = KeepAlivePool(proxy_url=self.proxy_url) if transport is None else None
        # ── Wave 39A 第一层：同域串行 + 跨域并发 ────────────────────────────
        # 一个域名一把可重入锁：``_attempt`` 里 force_full 重试会再进一次，用普通
        # Lock 会自锁死。锁的粒度是"这条 URL 的整个传输过程"，所以同一域名的两条
        # 下载严格串行——既有的礼貌间隔（Wiley 10s / Elsevier 0.25s …）因此不需要
        # 重算，跨域名则完全并行。
        self._host_locks: dict = {}
        self._host_locks_guard = threading.Lock()
        # ── Wave 39A 第二层：大文件分片 ──────────────────────────────────────
        # 显式参数优先（测试要能钉死 4 段），否则取配置；1 = 关闭。
        self.segments = _bounded(getattr(config, "download_segments", 1) if segments is None
                                 else segments, 1, 8)
        self.segment_min_mb = _bounded(
            getattr(config, "download_segment_min_mb", 4)
            if segment_min_mb is None else segment_min_mb, 1, 100)
        # ── Wave 39A：外部下载器 ────────────────────────────────────────────
        # ``external_entry`` 可注入（测试里给一个假驱动），否则在真正要用的时候
        # 按配置解析一次并缓存。
        self._external_entry = external_entry
        self._external_resolved = False

    def close(self) -> None:
        """释放 keep-alive 池里的空闲连接（可重复调用，永不抛）。

        池是"跨条目复用"的设计，所以下载器活着期间连接就该留着；但进程要退出、
        或调用方确定不再复用时，必须有个明确的收口——否则这些 socket 只能等到
        解释器 GC，进程级别的 ``-W error::ResourceWarning`` 会报一堆悬挂连接。
        """
        pool = self._keepalive
        self._keepalive = None
        if pool is not None:
            try:
                pool.close()
            except Exception:  # noqa: BLE001 - 收口不许抛
                pass

    # -- control -----------------------------------------------------------

    def pause(self) -> None:
        self._paused = True

    def stop(self) -> None:
        self._stopped = True

    def resume(self) -> None:
        self._paused = False
        self._stopped = False

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def stopped(self) -> bool:
        return self._stopped

    # -- main --------------------------------------------------------------

    def download(self, *, job_id: int, item_id: int, library_id: str, doi: str,
                 url: str, source: str = "generic_open_pdf", max_attempts: int = 2,
                 referer: str | None = None) -> DownloadOutcome:
        if self._stopped:
            raise DownloadError("E_STOPPED", "downloader is stopped")
        if self._paused:
            raise DownloadError("E_PAUSED", "downloader is paused")

        slot = self._resume_slot(job_id, item_id, source) or self.workspace.allocate(
            job_id=job_id, item_id=item_id, source=source, url=url)

        op_id = self._anchor(job_id, item_id, library_id, slot.path)
        attempt = 0
        last_code = "TRANSPORT_ERROR"
        last_reason = ""
        last_status = None
        while attempt < max_attempts:
            attempt += 1
            try:
                outcome, external_failure = self._transfer(
                    slot, url, doi=doi, source=source, referer=referer)
            except TempBudgetExceeded:
                self.workspace.discard(slot)
                self._abort(op_id)
                self._record(item_id, source, url, None, code="TEMP_BUDGET_EXCEEDED")
                raise
            if external_failure is not None:
                self._record(item_id, source, url, None, code=external_failure.code,
                             channel=external_failure.channel)
            if outcome.ok:
                self.workspace.release(slot)
                self.db.commit_file_operation(op_id, status="COMMITTED")
                self._record(item_id, source, url, outcome.http_status, code="CANDIDATES",
                             channel=outcome.channel)
                self.db.update_item_stage(item_id, "DOWNLOADED", state="DOWNLOADED")
                return outcome
            last_code = outcome.code
            last_reason = outcome.reason
            last_status = outcome.http_status
            self._record(item_id, source, url, outcome.http_status, code=outcome.code,
                         channel=outcome.channel)
            if outcome.code in RESUMABLE_INTERRUPTIONS:
                # Keep the PREPARED intent so a later resume() can pick it up.
                return outcome
            if outcome.code not in {"RATE_LIMITED", "SERVICE_UNAVAILABLE", "TIMEOUT", "TRANSPORT_ERROR"}:
                break
            self.sleep(min(2.0 ** attempt, 8.0))

        self._abort(op_id)
        # 403 / 404 / TRANSPORT_ERROR 既没写正文也谈不上续传：把 0 字节的 .part
        # 与 .meta.json 一起清掉，别让它们以"可续传槽"的身份堆在 temp/ 里。
        if slot.size == 0:
            self.workspace.discard(slot)
        # 保留最后一次失败的原因：上层要据此判 HTML_NOT_PDF / INVALID_PDF，
        # 一个空字符串会让"为什么失败"在日志里彻底消失。
        return DownloadOutcome(False, last_code, reason=last_reason,
                               http_status=last_status)

    # -- internals ---------------------------------------------------------

    def download_isolated(self, *, job_id: int, item_id: int, doi: str, url: str,
                          source: str = "generic_open_pdf", max_attempts: int = 2,
                          referer: str | None = None):
        """**零 DB 依赖**的单条下载，供 Stage-2 工作线程调用。

        复用 ``allocate`` / ``_attempt`` / ``sleep`` / ``release`` / ``discard``，
        但绝不触碰 ``self.db``：不 prepare/commit ``file_operations``、不写
        ``source_attempts``、不走 ``_resume_slot`` / ``_anchor`` / ``_abort``。
        SQLite 连接严禁跨线程，所以每次尝试的遥测以脱敏 ``attempts`` 列表返回，
        由主线程统一落库。

        返回 ``(DownloadOutcome, attempts)``；``attempts`` 每条含
        ``source`` / ``url``（已脱敏）/ ``http_status`` / ``code``。
        """
        if self._stopped:
            raise DownloadError("E_STOPPED", "downloader is stopped")
        if self._paused:
            raise DownloadError("E_PAUSED", "downloader is paused")

        slot = self.workspace.allocate(job_id=job_id, item_id=item_id, source=source,
                                       url=url)
        attempts: list[dict] = []
        attempt = 0
        last_code = "TRANSPORT_ERROR"
        last_reason = ""
        last_status = None
        while attempt < max_attempts:
            attempt += 1
            try:
                outcome, external_failure = self._transfer(
                    slot, url, doi=doi, source=source, referer=referer)
            except TempBudgetExceeded:
                self.workspace.discard(slot)
                attempts.append({"source": source, "url": sanitize_url(url),
                                 "http_status": None, "code": "TEMP_BUDGET_EXCEEDED"})
                raise
            if external_failure is not None:
                attempts.append({"source": source, "url": sanitize_url(url),
                                 "http_status": None, "code": external_failure.code,
                                 "channel": external_failure.channel,
                                 "detail": "channel=%s %s" % (external_failure.channel,
                                                              external_failure.reason)})
            attempts.append(self._attempt_row(source, url, outcome))
            if outcome.ok:
                self.workspace.release(slot)
                return outcome, attempts
            last_code = outcome.code
            last_reason = outcome.reason
            last_status = outcome.http_status
            if outcome.code in RESUMABLE_INTERRUPTIONS:
                # 保留 PREPARED 现场，等上层 resume() 接手。
                return outcome, attempts
            if outcome.code not in {"RATE_LIMITED", "SERVICE_UNAVAILABLE", "TIMEOUT",
                                    "TRANSPORT_ERROR"}:
                break
            self.sleep(min(2.0 ** attempt, 8.0))
        if slot.size == 0:
            self.workspace.discard(slot)
        return DownloadOutcome(False, last_code, reason=last_reason,
                               http_status=last_status), attempts

    def _resume_slot(self, job_id: int, item_id: int, source: str):
        prefix = OP_PREFIX % (job_id, item_id)
        for op in self.db.find_incomplete_operations():
            if op["action"] == "DOWNLOAD" and prefix in str(op["target_path"]):
                from pathlib import Path
                data_path = Path(op["target_path"])
                if not data_path.is_file():
                    return None
                meta_path = Path(str(data_path) + ".meta.json")
                if not meta_path.is_file():
                    return None
                import json
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    return None
                meta["active"] = True
                return self.workspace.adopt(data_path, meta)
        return None

    def _anchor(self, job_id: int, item_id: int, library_id: str, path) -> str:
        for op in self.db.find_incomplete_operations():
            if str(op["target_path"]) == str(path):
                return op["op_id"]
        return self.db.prepare_file_operation("DOWNLOAD", library_id, str(path))

    def _abort(self, op_id: str) -> None:
        try:
            self.db.commit_file_operation(op_id, status="ABORTED")
        except Exception:  # noqa: BLE001 - the op may already be committed
            pass

    def _content_authorization(self, url: str) -> str | None:
        """只对 OpenAlex 官方全文域返回 Bearer 头；其它站点一律 None。

        Key 只从环境变量读，返回值只进 HTTP 头——绝不进 URL、候选、meta 或日志。
        """
        return self._host_auth_headers(url).get("Authorization") or None

    def _host_auth_headers(self, url: str) -> dict:
        """按**目标域名**给出该带的鉴权头（V2.9）。

        三条铁律：

        * 凭证只发给它所属的那个主机，绝不做"全局默认头"；
        * 返回的 dict 只进 HTTP 请求头，不落 URL / 候选 / meta / 日志；
        * Elsevier 的 ``Accept`` 必须**精确**为 ``application/pdf``——带上
          ``,*/*`` 会让服务端走默认协商返回 XML 全文而不是 PDF。
        """
        host = _host_of(url)
        if not host:
            return {}
        if host in self._openalex_content_hosts:
            key = _first_env((OPENALEX_KEY_ENV,))
            return {"Authorization": "Bearer " + key} if key else {}
        if host in self._wiley_tdm_hosts:
            token = _first_env(WILEY_TDM_TOKEN_ENVS)
            return {"Wiley-TDM-Client-Token": token} if token else {}
        if host in self._elsevier_tdm_hosts:
            key = _first_env(ELSEVIER_KEY_ENVS)
            if not key:
                return {}
            headers = {"X-ELS-APIKey": key, "Accept": "application/pdf"}
            inst_token = _first_env(ELSEVIER_INSTTOKEN_ENVS)
            if inst_token:
                headers["X-ELS-Insttoken"] = inst_token
            return headers
        return {}

    def _throttle(self, url: str) -> None:
        """按域礼貌限速：预约下一个发送时刻，**锁外**再 sleep。"""
        interval = self._host_min_intervals.get(_host_of(url), 0.0)
        if interval <= 0:
            return
        host = _host_of(url)
        with self._pace_lock:
            now = time.monotonic()
            ready = max(now, self._next_send_at.get(host, 0.0))
            self._next_send_at[host] = ready + interval
            wait = ready - now
        if wait > 0:
            self.sleep(wait)

    # -- Wave 39A: per-host serialisation --------------------------------
    def _host_lock(self, url: str):
        """取该域名的那把可重入锁（同一个域名全局只有一个）。

        锁的粒度是"一次完整传输"：同一域名的两条下载因此严格串行，域名之间则
        完全并行。这不是性能妥协——它是"礼貌间隔仍然成立"的**前提**：两条并发
        请求同时命中 ``_throttle``，各自预约到的时刻仍然是串行化的，但传输本身
        会重叠，礼貌间隔等于白设。
        """
        host = _host_of(url) or "-"
        with self._host_locks_guard:
            lock = self._host_locks.get(host)
            if lock is None:
                lock = threading.RLock()
                self._host_locks[host] = lock
            return lock

    # -- Wave 39A: external downloader delegation -------------------------
    def external_entry(self):
        """当前生效的外部下载器条目；不可用/未配置/关闭时返回 ``None``。

        解析一次就缓存：``effective_downloaders`` 会做一次 IDM 安装位置探测（两次
        ``os.path.isfile``），每条候选都跑一遍毫无意义。
        """
        if self._external_resolved:
            return self._external_entry
        self._external_resolved = True
        if not bool(getattr(self.config, "external_downloader_enabled", False)):
            self._external_entry = None
            return None
        wanted = str(getattr(self.config, "default_downloader_id", "") or "").casefold()
        for entry in effective_downloaders(self.config):
            if entry.get("id") != wanted:
                continue
            if not entry.get("enabled", True):
                self._external_entry = None
                return None
            if entry.get("kind") == "cli" and not entry.get("resolved_executable"):
                self._external_entry = None
                return None
            self._external_entry = entry
            return self._external_entry
        self._external_entry = None
        return None

    def _external_allowed(self, url: str, source: str) -> bool:
        """这条候选能不能交给外部进程。

        五条拒绝，任一命中就留在内置下载器：

        * 外部下载器没开 / 没解析出可用条目；
        * 来源是受保护 TDM 或 L2 影子库（它们要凭证或浏览器头，外部进程给不了）；
        * 目标域会拿到鉴权头（Key / Token / Cookie 一律不出本进程）；
        * 不是 http(s) 直链；
        * 服务端公布的体积低于 ``external_downloader_min_mb``（>0 时）。
        """
        entry = self.external_entry()
        if entry is None:
            return False
        name = str(source or "").strip().casefold()
        if name in {str(item).casefold() for item in PROTECTED_DOWNLOAD_SOURCES}:
            return False
        if _is_shadow_source(name):
            return False
        if self._host_auth_headers(url):
            return False
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        if parts.scheme.casefold() not in ("http", "https") or not parts.hostname:
            return False
        if parts.username is not None or parts.password is not None:
            # ``https://user:pw@host/...`` 里的凭证会被原样写进外部进程的命令行
            # （cli 驱动）或 RPC 参数（aria2），那等于把口令交给第三方程序。
            return False
        return True

    def _try_external(self, slot, url: str, *, source: str, referer=None):
        """尝试把这条直链交给外部下载器；``None`` 表示"回退内置下载器"。

        返回 ``DownloadOutcome`` 时，文件已经在 ``slot.path`` 上、SHA-256 已经算好，
        与内置通道的产物**完全同形**——后续 ``pdf_tech`` / ``identity`` /
        ``archive_verified`` 一个字都不用改。
        """
        if not self._external_allowed(url, source):
            return None
        entry = self.external_entry()
        min_mb = int(getattr(self.config, "external_downloader_min_mb", 0) or 0)
        if min_mb > 0:
            # 体积无从判断就不委托：宁可走内置（一定能下），也不赌。
            hint = self._size_hint(url, self._request_headers(url, source, referer))
            if hint is None or hint < min_mb * 1024 * 1024:
                return None
        channel = "external:%s" % (entry.get("id") or "unknown")
        try:
            result = delegate_to_external(entry, url=url, dest=slot.path,
                                          sleep=self.sleep)
        except ExternalDownloadError as exc:  # pragma: no cover - delegate 已收束
            return DownloadOutcome(False, exc.code, reason=exc.detail, channel=channel)
        if not result.ok:
            return DownloadOutcome(False, result.code or "E_DOWNLOADER_ERROR",
                                   reason=result.detail, channel=channel)
        try:
            body = Path(slot.path).read_bytes()
        except OSError as exc:
            return DownloadOutcome(False, "TRANSFER_INTERRUPTED",
                                   reason=type(exc).__name__, channel=channel)
        if not body:
            return DownloadOutcome(False, "E_DOWNLOADER_EMPTY",
                                   reason="external produced an empty file", channel=channel)
        if _looks_like_html(body[:PEEK_LIMIT]):
            # 外部进程可能把风控页当文件存下来了。一个字节都不留。
            return DownloadOutcome(False, "HTML_NOT_PDF", reason="html body", channel=channel)
        meta = slot.meta
        meta.update({"bytes_written": len(body), "active": True, "channel": channel})
        slot.save_meta()
        return DownloadOutcome(True, "DOWNLOADED", path=str(slot.path),
                               sha256=hashlib.sha256(body).hexdigest(),
                               bytes_written=len(body), resumed=False,
                               http_status=None, reason="EXTERNAL", channel=channel)

    def _size_hint(self, url: str, headers: dict):
        """``Content-Length`` 探测（只对 ``external_downloader_min_mb > 0`` 用）。

        ``Range: bytes=0-0`` 是最便宜的一次探测：支持分片的服务端回 206 +
        ``Content-Range``，不支持的很可能直接回 200 全量——后者立刻关掉响应，
        连一个字节都不读。**探测失败一律返回 ``None``**，绝不因此判下载失败。
        """
        probe = dict(headers or {})
        probe["Range"] = "bytes=0-0"
        try:
            response = self._open(url, probe)
        except Exception:  # noqa: BLE001 - 探测失败只是"不知道体积"
            return None
        with response:
            status = getattr(response, "status", 200)
            if status == 206:
                return _content_range_total(response.headers.get("Content-Range"))
            if status == 200:
                try:
                    length = int(response.headers.get("Content-Length") or -1)
                except (TypeError, ValueError):
                    return None
                return length if length > 0 else None
        return None

    def _transfer(self, slot, url: str, *, doi: str, source: str = "",
                  referer=None) -> tuple:
        """一次"下载这条候选"的完整动作，返回 ``(outcome, external_failure)``。

        三件事按固定顺序发生：

        1. 拿该域名的串行锁（同域严格串行，跨域并行）；
        2. 条件具备时先交给外部下载器；失败就把失败本身带回给调用方记账，
           **然后**照常走内置通道——外部失败绝不影响这条文献能不能拿到；
        3. 内置通道（含分片与单流）。
        """
        external_failure = None
        with self._host_lock(url):
            if not self._stopped and not self._paused:
                external = self._try_external(slot, url, source=source, referer=referer)
                if external is not None:
                    if external.ok:
                        return external, None
                    external_failure = external
            return self._attempt(slot, url, doi=doi, source=source,
                                 referer=referer), external_failure

    # -- Wave 39A: segmented transfer -------------------------------------
    def _segmented_eligible(self, url: str, status: int, headers, total: int) -> bool:
        """分片该不该上：段数 > 1、体积够大、服务端声明支持、且该域不限速。"""
        if self.segments <= 1 or status != 200:
            return False
        if total < self.segment_min_mb * 1024 * 1024:
            return False
        if not _accept_ranges(headers.get("Accept-Ranges")):
            return False
        # 有礼貌间隔的域（Wiley 10s / Elsevier 0.25s / 校园直连 1.5s）不切段：
        # 4 段并发会让"每 10 秒一篇"变成 40 秒，而且对着付费 API 开 4 条连接
        # 本身就是失礼。
        return self._host_min_intervals.get(_host_of(url), 0.0) <= 0

    def _segmented(self, slot, url: str, headers: dict, total: int,
                   etag, last_modified) -> DownloadOutcome | None:
        """多线程 ``Range`` 拉取 → 逐段校验长度 → 顺序合并 → 完整 SHA-256。

        ``None`` 表示"这次分片没成，请回退单流"：任何一个分段异常（200 而不是
        206、416/5xx、长度不符、超时）都走这条路。分片是加速，不是唯一通道——
        一条本来能下成功的文献绝不该因为分片失败而失败。
        """
        dest = Path(slot.path)
        parts = _split_range(total, self.segments)
        segment_paths = [dest.with_name("%s.seg%d" % (dest.name, index))
                         for index in range(len(parts))]
        try:
            # 分段落盘的总量就是 total，先整体过一遍配额：等到写了 3/4 才发现装不下，
            # 那 3/4 已经占着 temp/ 了。
            self.workspace.check_growth(0, total)
        except TempBudgetExceeded:
            raise
        digest = hashlib.sha256()
        try:
            self._fetch_segments(url, headers, parts, segment_paths)
            with open(dest, "wb") as out:
                for index, path in enumerate(segment_paths):
                    expected = parts[index][1] - parts[index][0] + 1
                    written = 0
                    with open(path, "rb") as stream:
                        for chunk in iter(lambda: stream.read(CHUNK), b""):
                            out.write(chunk)
                            digest.update(chunk)
                            written += len(chunk)
                    if written != expected:
                        return None
            meta = slot.meta
            meta.update({"etag": etag, "last_modified": last_modified, "active": True,
                         "bytes_written": total})
            slot.save_meta()
            return DownloadOutcome(True, "DOWNLOADED", path=str(dest),
                                   sha256=digest.hexdigest(), bytes_written=total,
                                   resumed=False, http_status=206, reason="SEGMENTED",
                                   channel=CHANNEL_SEGMENTED)
        except TempBudgetExceeded:
            raise
        except Exception:  # noqa: BLE001 - 分片失败一律回退单流
            return None
        finally:
            # 分段文件绝不留到下一轮：它们在 temp/ 里既不叫 .part 也不带 meta，
            # 留着就是纯垃圾，而 temp/ 是全局配额。
            for path in segment_paths:
                try:
                    path.unlink()
                except OSError:
                    pass

    def _fetch_segments(self, url: str, headers: dict, parts: list,
                        segment_paths: list) -> None:
        """并发拉取每一段；任何一段失败就把异常抛出去（由 ``_segmented`` 收）。"""
        from concurrent.futures import ThreadPoolExecutor

        def _one(index: int) -> None:
            start, end = parts[index]
            probe = dict(headers or {})
            probe.pop("Range", None)
            probe.pop("If-Range", None)
            probe["Range"] = "bytes=%d-%d" % (start, end)
            expected = end - start + 1
            # transport 已经注入时不额外开连接池；否则分片本身就是要并发，直接
            # 用 urlopen（KeepAlivePool 的池是"复用"而不是"并发份额"）。
            response = self._open(url, probe)
            with response:
                status = getattr(response, "status", 200)
                if status != 206:
                    raise DownloadError("E_SEGMENT_NOT_PARTIAL", "HTTP %s" % status)
                written = 0
                with open(segment_paths[index], "wb") as out:
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        written += len(chunk)
                if written != expected:
                    raise DownloadError("E_SEGMENT_SHORT",
                                        "%d of %d bytes" % (written, expected))

        with ThreadPoolExecutor(max_workers=max(1, len(parts))) as pool:
            futures = [pool.submit(_one, index) for index in range(len(parts))]
            for future in futures:
                future.result()

    def _request_headers(self, url: str, source, referer=None) -> dict:
        """这次请求该带的头：UA / Accept / （L2 专用）Referer / 域隔离鉴权头。

        抽成独立方法是为了让 ``_try_external`` 的体积探测与 ``_attempt`` 用**同一份**
        头：两条路对同一个 URL 的前提必须一致，否则"探测说 5 MB、下载却拿到风控页"
        这种错位会很难查。
        """
        headers = {"User-Agent": USER_AGENT, "Accept": "application/pdf,*/*"}
        # L2 影子库镜像才换浏览器 UA + Referer：L1 的请求头逐字节不变。
        # 这里只动这两个头；鉴权头仍由 ``_host_auth_headers`` 按目标域隔离，
        # 所以 Sci-Hub 永远拿不到任何 L1 的 API Key / Token。
        if _is_shadow_source(source):
            headers["User-Agent"] = BROWSER_UA
            # 来源站优先：镜像常把 PDF 托管在另一个域（sci-hub.vg → sci.bban.top），
            # 那个域只放行"来自镜像"的 Referer。没有可信来源站才退回同源。
            referer_header = _clean_referer(referer) or _same_origin_referer(url)
            if referer_header:
                headers["Referer"] = referer_header
        # 域隔离鉴权：Elsevier 的 Accept 会覆盖上面那个宽松值（必须精确）。
        headers.update(self._host_auth_headers(url))
        return headers

    def _opener_for(self, headers):
        """urllib 回退路径：带凭证的请求改用挂了 ``_SafeRedirectHandler`` 的 opener。

        没有凭证的请求原样走 ``urlopen``——既有行为（含测试对 ``urlopen`` 的
        monkeypatch）必须逐字节保持不变。
        """
        if self._opener is not None:
            return self._opener
        if not any(str(name).casefold() in SENSITIVE_REDIRECT_HEADERS
                   for name in (headers or {})):
            return None
        if self._safe_opener is None:
            self._safe_opener = urllib.request.build_opener(_SafeRedirectHandler())
        return self._safe_opener

    def peek_text(self, url: str, *, limit: int = PEEK_LIMIT):
        """只读取回一小段 HTML（落地页轻提取用）：不建槽、不写盘、不记账。

        **绝不**附加机构 TDM 凭证：这是给"公开落地页"用的轻量读取，带上
        ``Wiley-TDM-Client-Token`` / ``X-ELS-APIKey`` 只会白烧配额。
        """
        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*"}
        authorization = self._content_authorization(url)
        if authorization:
            headers["Authorization"] = authorization
        try:
            response = self._open(url, headers)
        except (urllib.error.HTTPError, urllib.error.URLError, OSError, ValueError,
                KeepAliveError):
            return None
        with response:
            status = getattr(response, "status", 200)
            if status != 200:
                return None
            try:
                raw = response.read(max(1, int(limit)))
            except (OSError, ConnectionError):
                return None
        return raw.decode("utf-8", "replace")

    def _attempt(self, slot, url: str, *, doi: str, force_full: bool = False,
                 source: str = "", referer: str | None = None) -> DownloadOutcome:
        existing = slot.size if slot.path.exists() else 0
        meta = slot.meta
        headers = self._request_headers(url, source or (meta or {}).get("source"), referer)
        # 已 ``release()`` 的槽位（``active == False``）是校验失败的现场：文件已经是
        # 完整 PDF，路径还写在 ``state["worst"]["detail"]`` 里等人工复核。对它发
        # ``Range: bytes=<完整长度>-`` 只会换来 ``HTTP 416``（Range 起点越过文件末尾），
        # 所以续传必须同时满足"这槽还活着 + 有校验标记"。
        released = meta.get("active") is False
        resumable = (not force_full and not released and existing > 0
                     and bool(meta.get("etag") or meta.get("last_modified")))
        if resumable:
            headers["Range"] = "bytes=%d-" % existing
            if meta.get("etag"):
                headers["If-Range"] = meta["etag"]

        self._throttle(url)
        try:
            response = self._open(url, headers)
        except urllib.error.HTTPError as exc:
            return self._http_failure(exc.code)
        except KeepAliveError as exc:
            # 池层面的终态错误（重定向过多等）：与非 2xx 一样按传输失败处理。
            return DownloadOutcome(False, "TRANSPORT_ERROR", reason=type(exc).__name__)
        except (urllib.error.URLError, OSError) as exc:
            return DownloadOutcome(False, "TRANSPORT_ERROR", reason=type(exc).__name__)

        with response:
            status = getattr(response, "status", 200)
            if status not in (200, 206):
                return self._http_failure(status)
            content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip()
            if content_type.casefold() in _REJECT_CONTENT_TYPES:
                # 落地页 / 风控页 / Elsevier 的 XML TDM 合同：立刻关掉响应，
                # 一个字节都不落盘，空槽也顺手清掉（别留成"可续传"）。
                if slot.size == 0:
                    self.workspace.discard(slot)
                return DownloadOutcome(False, "HTML_NOT_PDF", http_status=status,
                                       reason=content_type[:80])
            etag = response.headers.get("ETag")
            last_modified = response.headers.get("Last-Modified")

            # ── Wave 39A 第二层：大文件分片 ────────────────────────────────
            # 只有"全新下载 + 服务端声明 Accept-Ranges + 体积够大 + 该域不限速"
            # 四条同时成立才切段。探测用的就是这一次响应头，**不额外发 HEAD**：
            # 不支持 HEAD 的服务器（405/501）因此根本没有机会把下载搞失败。
            try:
                declared_total = int(response.headers.get("Content-Length") or -1)
            except (TypeError, ValueError):
                declared_total = -1
            if (not resumable and declared_total > 0
                    and self._segmented_eligible(url, status, response.headers,
                                                 declared_total)):
                # 直接 return 会关掉这条响应（``with`` 块退出），我们已经知道
                # 该拿多少字节，没必要先把整份单流读完再丢弃。
                segmented = self._segmented(slot, url, headers, declared_total,
                                            etag, last_modified)
                if segmented is not None:
                    return segmented

            resumed = False
            if status == 206 and resumable:
                if etag and meta.get("etag") and etag != meta["etag"]:
                    # The entity moved: drop the partial bytes and fetch it whole.
                    return self._attempt(slot, url, doi=doi, force_full=True,
                                         source=source, referer=referer)
                resumed = True
                mode = "ab"
            else:
                existing = 0
                mode = "wb"
                if resumable:
                    # 200 means the server ignored Range: restart honestly.
                    pass

            digest = hashlib.sha256()
            written = 0
            if resumed:
                with open(slot.path, "rb") as stream:
                    for chunk in iter(lambda: stream.read(CHUNK), b""):
                        digest.update(chunk)
                written = existing

            try:
                expected_length = int(response.headers.get("Content-Length") or -1)
            except (TypeError, ValueError):
                expected_length = -1
            meta.update({"etag": etag, "last_modified": last_modified, "active": True})
            slot.save_meta()

            html_body = False
            first_chunk = True
            try:
                with open(slot.path, mode) as out:
                    while True:
                        chunk = response.read(CHUNK)
                        if not chunk:
                            break
                        if first_chunk and existing == 0 and _looks_like_html(chunk):
                            # 服务端声称是 PDF，正文却是网页：立刻停手，别写盘。
                            html_body = True
                            break
                        first_chunk = False
                        self.workspace.check_growth(existing + written, len(chunk))
                        out.write(chunk)
                        digest.update(chunk)
                        written += len(chunk)
                        meta["bytes_written"] = existing + written
            except TempBudgetExceeded:
                slot.save_meta()
                raise
            except (OSError, ConnectionError) as exc:
                slot.save_meta()
                return DownloadOutcome(False, "TRANSFER_INTERRUPTED", reason=type(exc).__name__)

            if html_body:
                slot.save_meta()
                self.workspace.discard(slot)
                return DownloadOutcome(False, "HTML_NOT_PDF", http_status=status,
                                       reason="html body")

        total = written  # written already includes the resumed prefix
        expected_total = (existing + expected_length) if status == 206 and expected_length >= 0 else expected_length
        if expected_total >= 0 and total != expected_total:
            slot.save_meta()
            return DownloadOutcome(False, "TRANSFER_INTERRUPTED",
                                   reason="short body: %d of %d bytes" % (total, expected_total),
                                   http_status=status)
        meta["bytes_written"] = total
        slot.save_meta()
        return DownloadOutcome(True, "DOWNLOADED", path=str(slot.path), sha256=digest.hexdigest(),
                               bytes_written=total, resumed=resumed, http_status=status,
                               reason="RESUMED" if resumed else "FRESH")

    def _open(self, url: str, headers: dict):
        if self.transport is not None:
            return self.transport.open_stream(url, headers)
        # 只有"没人碰过 _opener"时才走连接池：测试替换成假 opener 后必须走旧路径。
        if self._keepalive is not None and self._opener is self._default_opener:
            return self._keepalive.open_stream(url, headers=headers, timeout=15.0)
        request = urllib.request.Request(url, headers=headers)
        opener = self._opener_for(headers)
        if opener is not None:
            return opener.open(request, timeout=15)
        return urllib.request.urlopen(request, timeout=15)

    def _http_failure(self, status: int | None) -> DownloadOutcome:
        mapping = {403: "FORBIDDEN", 404: "NOT_FOUND", 429: "RATE_LIMITED",
                   500: "SERVICE_UNAVAILABLE", 503: "SERVICE_UNAVAILABLE"}
        return DownloadOutcome(False, mapping.get(status, "HTTP_%s" % status),
                               http_status=status)

    def _record(self, item_id: int, source: str, url: str, status: int | None, *,
                code: str, channel: str = CHANNEL_SINGLE) -> None:
        """写一条脱敏遥测；下载通道只在**不是**默认单流时才进 ``detail``。

        默认单流的行与 Wave 38A 逐字节相同——既有断言因此一条都不用改；只有
        "分片"和"外部下载器"这两种新通道才多出一个 ``channel=`` 字段，这正是
        前端要显示"这份 PDF 是谁搬进来的"所需要的。
        """
        detail = "" if channel in ("", CHANNEL_SINGLE) else "channel=%s" % channel
        try:
            self.db.record_source_attempt(item_id, source, sanitize_url(url), status, code,
                                          detail=detail)
        except TypeError:  # 旧签名（测试替身/外部集成）不含 detail
            try:
                self.db.record_source_attempt(item_id, source, sanitize_url(url),
                                              status, code)
            except Exception:  # noqa: BLE001 - telemetry must not break the transfer
                pass
        except Exception:  # noqa: BLE001 - telemetry must not break the transfer
            pass

    @staticmethod
    def _attempt_row(source: str, url: str, outcome: "DownloadOutcome") -> dict:
        """``download_isolated`` 的一条遥测行；默认单流不带 ``channel``。"""
        row = {"source": source, "url": sanitize_url(url),
               "http_status": outcome.http_status, "code": outcome.code}
        if outcome.channel not in ("", CHANNEL_SINGLE):
            row["channel"] = outcome.channel
            row["detail"] = "channel=%s" % outcome.channel
        return row


    # -- M5B: controlled batch execution (A-16) ----------------------------

    def download_batch(self, items, *, on_item=None, on_before_dispatch=None) -> dict:
        """Run items one at a time; pause stops *dispatching*, never the in-flight item.

        ``pause()`` is only honoured between items, so the current transfer always
        reaches a safe boundary (slot released, intent committed, DB updated).
        ``stop()`` additionally records what was left untouched.
        """
        completed = []
        outstanding = []
        self._in_flight = 0

        for index, item in enumerate(items):
            if self._stopped:
                outstanding = list(items[index:])
                return {"completed": completed, "outstanding": outstanding,
                        "paused": False, "stopped": True}
            if self._paused:
                outstanding = list(items[index:])
                return {"completed": completed, "outstanding": outstanding,
                        "paused": True, "stopped": False}
            if on_before_dispatch is not None:
                on_before_dispatch(item)

            self._in_flight = 1
            try:
                outcome = self.download(job_id=item["job_id"], item_id=item["item_id"],
                                        library_id=item["library_id"], doi=item["doi"],
                                        url=item["url"], source=item.get("source", "generic_open_pdf"))
            finally:
                self._in_flight = 0
            completed.append({"item": item, "outcome": outcome})
            if on_item is not None:
                on_item(item, outcome)

        return {"completed": completed, "outstanding": [], "paused": self._paused,
                "stopped": self._stopped}

    @property
    def in_flight(self) -> int:
        return self._in_flight
