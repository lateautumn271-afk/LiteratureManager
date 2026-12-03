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
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import urlsplit

from ..keepalive import KeepAliveError, KeepAlivePool
from ..portable import PortableConfig
from .sources import USER_AGENT, sanitize_url
from .temp_workspace import TempBudgetExceeded, TempWorkspace

CHUNK = 64 * 1024
OP_PREFIX = "j%d-i%d-"
# OpenAlex 官方全文托管：只对这个域名附加 Bearer 鉴权头（绝不发给第三方站点）。
OPENALEX_CONTENT_HOSTS = ("content.openalex.org",)
# 与 builtin_sources.openalex 里的常量同名同义；这里独立写一份，避免下载器为了
# 一个字符串去触发整个 builtin_sources 包的导入。
OPENALEX_KEY_ENV = "OPENALEX_API_KEY"
# 落地页轻提取的大小上限（只读，不落盘）。
PEEK_LIMIT = 256 * 1024
RESUMABLE_INTERRUPTIONS = {"TRANSFER_INTERRUPTED"}

# 明确是网页/纯文本的响应头：直接判 HTML_NOT_PDF，不写一个字节。
HTML_CONTENT_TYPES = {"text/html", "application/xhtml+xml", "text/plain"}
# 首块正文的网页特征：Elsevier/Wiley 风控页、HAL 落地页都以这些开头。
HTML_PREFIXES = (b"<!doctype", b"<html", b"<?xml")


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


class StreamDownloader:
    def __init__(self, workspace: TempWorkspace, db, config: PortableConfig, *,
                 transport=None, sleep=time.sleep,
                 openalex_content_hosts=None) -> None:
        self.workspace = workspace
        self.db = db
        self.config = config
        self.transport = transport
        self.sleep = sleep
        self._paused = False
        self._stopped = False
        self._in_flight = 0
        # 只有这些域名会拿到 OpenAlex 的 Bearer 头；测试可注入 127.0.0.1 覆盖。
        hosts = (OPENALEX_CONTENT_HOSTS if openalex_content_hosts is None
                 else openalex_content_hosts)
        self._openalex_content_hosts = tuple(
            str(host).strip().casefold() for host in hosts or () if str(host).strip())
        # Q11：共享代理只作用于本下载器的 opener。transport 已注入时由它自己负责；
        # 不提供 proxy_url 就沿用系统默认（含系统代理 / Mihomo TUN），
        # TLS 校验保持默认级别，绝不改成 unverified。
        self.proxy_url = getattr(config, "proxy_url", None) if transport is None else None
        self._opener = None
        if self.proxy_url:
            handler = urllib.request.ProxyHandler({"http": self.proxy_url,
                                                   "https": self.proxy_url})
            self._opener = urllib.request.build_opener(handler)
        # 记住"默认 opener"：只有它才允许接管到 Keep-Alive 池。测试/外部把
        # ``_opener`` 换成假 opener 时，行为必须与旧版逐字节一致。
        self._default_opener = self._opener
        # PDF 流同样吃冷 TLS 握手的亏（每条候选 8–9s）。transport 已注入时由它自己
        # 负责连接复用，这里不再叠一层池。
        self._keepalive = KeepAlivePool(proxy_url=self.proxy_url) if transport is None else None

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
                 url: str, source: str = "generic_open_pdf", max_attempts: int = 2) -> DownloadOutcome:
        if self._stopped:
            raise DownloadError("E_STOPPED", "downloader is stopped")
        if self._paused:
            raise DownloadError("E_PAUSED", "downloader is paused")

        slot = self._resume_slot(job_id, item_id, source) or self.workspace.allocate(
            job_id=job_id, item_id=item_id, source=source)

        op_id = self._anchor(job_id, item_id, library_id, slot.path)
        attempt = 0
        last_code = "TRANSPORT_ERROR"
        last_reason = ""
        last_status = None
        while attempt < max_attempts:
            attempt += 1
            try:
                outcome = self._attempt(slot, url, doi=doi)
            except TempBudgetExceeded:
                self.workspace.discard(slot)
                self._abort(op_id)
                self._record(item_id, source, url, None, code="TEMP_BUDGET_EXCEEDED")
                raise
            if outcome.ok:
                self.workspace.release(slot)
                self.db.commit_file_operation(op_id, status="COMMITTED")
                self._record(item_id, source, url, outcome.http_status, code="CANDIDATES")
                self.db.update_item_stage(item_id, "DOWNLOADED", state="DOWNLOADED")
                return outcome
            last_code = outcome.code
            last_reason = outcome.reason
            last_status = outcome.http_status
            self._record(item_id, source, url, outcome.http_status, code=outcome.code)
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
                          source: str = "generic_open_pdf", max_attempts: int = 2):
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

        slot = self.workspace.allocate(job_id=job_id, item_id=item_id, source=source)
        attempts: list[dict] = []
        attempt = 0
        last_code = "TRANSPORT_ERROR"
        last_reason = ""
        last_status = None
        while attempt < max_attempts:
            attempt += 1
            try:
                outcome = self._attempt(slot, url, doi=doi)
            except TempBudgetExceeded:
                self.workspace.discard(slot)
                attempts.append({"source": source, "url": sanitize_url(url),
                                 "http_status": None, "code": "TEMP_BUDGET_EXCEEDED"})
                raise
            attempts.append({"source": source, "url": sanitize_url(url),
                             "http_status": outcome.http_status, "code": outcome.code})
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
        try:
            host = (urlsplit(url).hostname or "").casefold()
        except ValueError:
            return None
        if not host or host not in self._openalex_content_hosts:
            return None
        key = (os.environ.get(OPENALEX_KEY_ENV) or "").strip()
        return ("Bearer " + key) if key else None

    def peek_text(self, url: str, *, limit: int = PEEK_LIMIT):
        """只读取回一小段 HTML（落地页轻提取用）：不建槽、不写盘、不记账。"""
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

    def _attempt(self, slot, url: str, *, doi: str, force_full: bool = False) -> DownloadOutcome:
        existing = slot.size if slot.path.exists() else 0
        meta = slot.meta
        headers = {"User-Agent": USER_AGENT, "Accept": "application/pdf,*/*"}
        authorization = self._content_authorization(url)
        if authorization:
            headers["Authorization"] = authorization
        resumable = (not force_full and existing > 0
                     and bool(meta.get("etag") or meta.get("last_modified")))
        if resumable:
            headers["Range"] = "bytes=%d-" % existing
            if meta.get("etag"):
                headers["If-Range"] = meta["etag"]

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
            if content_type.casefold() in HTML_CONTENT_TYPES:
                # 落地页 / 风控页：立刻关掉响应，一个字节都不落盘。
                if slot.size == 0:
                    self.workspace.discard(slot)  # 别把空槽留在 temp/ 里当"可续传"
                return DownloadOutcome(False, "HTML_NOT_PDF", http_status=status,
                                       reason=content_type[:80])
            etag = response.headers.get("ETag")
            last_modified = response.headers.get("Last-Modified")

            resumed = False
            if status == 206 and resumable:
                if etag and meta.get("etag") and etag != meta["etag"]:
                    # The entity moved: drop the partial bytes and fetch it whole.
                    return self._attempt(slot, url, doi=doi, force_full=True)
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
        if self._opener is not None:
            return self._opener.open(request, timeout=15)
        return urllib.request.urlopen(request, timeout=15)

    def _http_failure(self, status: int | None) -> DownloadOutcome:
        mapping = {403: "FORBIDDEN", 404: "NOT_FOUND", 429: "RATE_LIMITED",
                   500: "SERVICE_UNAVAILABLE", 503: "SERVICE_UNAVAILABLE"}
        return DownloadOutcome(False, mapping.get(status, "HTTP_%s" % status),
                               http_status=status)

    def _record(self, item_id: int, source: str, url: str, status: int | None, *,
                code: str) -> None:
        try:
            self.db.record_source_attempt(item_id, source, sanitize_url(url), status, code)
        except Exception:  # noqa: BLE001 - telemetry must not break the transfer
            pass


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
