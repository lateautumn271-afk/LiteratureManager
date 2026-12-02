"""纯标准库 HTTP/1.1 Keep-Alive 连接池（零第三方依赖）。

为什么需要它：代理 / Mihomo TUN 环境下，`api.crossref.org` 与 `api.openalex.org`
的**冷 TLS 握手**实测要 7.8–9.0 秒，而同一连接上第 2..N 次请求只要 0.39–1.19 秒。
``urllib`` 每次都新建 ``HTTPSConnection``，等于每条文献都重付一次握手成本——这正
是 Genetics 那批 34 条里 26 条"超时"的真实原因（不是网慢，是每次都握不上手）。

约束：

* 只用 ``http.client`` / ``ssl`` / ``threading`` / ``urllib.parse`` / ``time``；
* TLS 证书校验保持默认级别——**绝不**关闭校验、也不改任何系统代理设置；
* 有代理时只接受 ``http://`` / ``https://``；HTTPS 走 ``set_tunnel``；
* 旧连接遇到断连类异常时透明新建 1 次重试，不消耗上层重试配额。
"""
from __future__ import annotations

import http.client
import ssl
import threading
import time
import urllib.parse

MAX_IDLE_PER_BUCKET = 4
IDLE_TTL_SECONDS = 45.0
MAX_REDIRECTS = 5
USER_AGENT = "LiteratureManager/1.0 (keep-alive; no credential storage)"

_REDIRECT_CODES = {301, 302, 303, 307, 308}


class KeepAliveError(RuntimeError):
    """池层面的终态错误（重定向过多等）。"""


def _recoverable_errors() -> tuple:
    errors = [http.client.RemoteDisconnected, http.client.BadStatusLine,
              BrokenPipeError, ConnectionResetError, ConnectionAbortedError]
    ssl_eof = getattr(ssl, "SSLEOFError", None)
    if ssl_eof is not None:
        errors.append(ssl_eof)
    return tuple(errors)


# 旧连接"对方已经安静关了"的所有表现：这些都只值得"换一条新连接再试一次"。
_RECOVERABLE = _recoverable_errors()


def _split(url: str):
    parts = urllib.parse.urlsplit(url)
    scheme = (parts.scheme or "https").casefold()
    host = parts.hostname or ""
    port = parts.port or (443 if scheme == "https" else 80)
    return parts, scheme, host, port


class KeepAlivePool:
    """按 ``(scheme, host, port, proxy_url)`` 分桶的空闲连接池。"""

    def __init__(self, *, proxy_url: str | None = None,
                 max_idle: int = MAX_IDLE_PER_BUCKET,
                 idle_ttl: float = IDLE_TTL_SECONDS) -> None:
        self.proxy_url = (proxy_url or "").strip() or None
        if self.proxy_url:
            scheme = self.proxy_url.split("://", 1)[0].casefold()
            if scheme not in ("http", "https"):
                raise ValueError("代理地址只支持 http:// 或 https://")
        self.max_idle = max(1, int(max_idle))
        self.idle_ttl = max(1.0, float(idle_ttl))
        self._lock = threading.Lock()
        self._idle: dict[tuple, list] = {}
        self._closed = False

    # ------------------------------------------------------------------ #
    # 连接管理
    # ------------------------------------------------------------------ #
    def _connect(self, key: tuple):
        scheme, host, port, _proxy = key
        timeout = 10.0
        if self.proxy_url:
            proxy = urllib.parse.urlsplit(self.proxy_url)
            proxy_host = proxy.hostname or ""
            proxy_port = proxy.port or (443 if proxy.scheme.casefold() == "https" else 80)
            if scheme == "https":
                conn = http.client.HTTPSConnection(
                    proxy_host, proxy_port, timeout=timeout,
                    context=ssl.create_default_context())          # 默认校验，不削弱
                conn.set_tunnel(host, port)
                return conn
            return http.client.HTTPConnection(proxy_host, proxy_port, timeout=timeout)
        if scheme == "https":
            return http.client.HTTPSConnection(
                host, port, timeout=timeout, context=ssl.create_default_context())
        return http.client.HTTPConnection(host, port, timeout=timeout)

    def _take(self, key: tuple):
        """取一条空闲连接；返回 ``(conn | None, reused)``。"""
        now = time.monotonic()
        with self._lock:
            bucket = self._idle.get(key) or []
            while bucket:
                conn, used_at = bucket.pop()
                if now - used_at > self.idle_ttl or getattr(conn, "sock", None) is None:
                    _safe_close(conn)
                    continue
                return conn, True
        return None, False

    def _put(self, key: tuple, conn) -> None:
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            if len(bucket) < self.max_idle and not self._closed:
                bucket.append((conn, time.monotonic()))
                return
        _safe_close(conn)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            buckets = list(self._idle.values())
            self._idle.clear()
        for bucket in buckets:
            for conn, _ in bucket:
                _safe_close(conn)

    # ------------------------------------------------------------------ #
    # 请求
    # ------------------------------------------------------------------ #
    def request(self, url: str, *, headers: dict | None = None, timeout: float = 10.0,
                max_bytes: int | None = None) -> tuple:
        """GET 一个 URL，返回 ``(status, headers, body)``；最多跟随 5 跳重定向。

        跨主机重定向会**剥掉 Authorization**：凭据只发给它本来要去的那个主机。
        """
        merged = {"User-Agent": USER_AGENT, "Connection": "keep-alive",
                  "Accept-Encoding": "identity"}
        merged.update({str(k): str(v) for k, v in (headers or {}).items()})
        current = url
        for _hop in range(MAX_REDIRECTS + 1):
            status, resp_headers, body = self._request_once(current, merged, timeout, max_bytes)
            location = resp_headers.get("location") or ""
            if status in _REDIRECT_CODES and location:
                target = urllib.parse.urljoin(current, location)
                _, old_scheme, old_host, old_port = _split(current)
                _, new_scheme, new_host, new_port = _split(target)
                if (new_scheme, new_host, new_port) != (old_scheme, old_host, old_port):
                    merged = {k: v for k, v in merged.items() if k.lower() != "authorization"}
                current = target
                continue
            return status, resp_headers, body
        raise KeepAliveError("重定向超过 %d 次：%s" % (MAX_REDIRECTS, url))

    def _request_once(self, url: str, headers: dict, timeout: float,
                      max_bytes: int | None) -> tuple:
        parts, scheme, host, port = _split(url)
        if scheme not in ("http", "https"):
            raise KeepAliveError("只支持 http/https：%s" % url)
        key = (scheme, host, port, self.proxy_url)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        request_target = path
        if self.proxy_url and scheme == "http":
            # 明文代理用绝对 URI（CONNECT 只用于 https）。
            request_target = urllib.parse.urlunsplit((scheme, parts.netloc, parts.path or "/",
                                                      parts.query, ""))
        for attempt in (0, 1):
            conn, reused = self._take(key)
            try:
                if conn is None:
                    conn = self._connect(key)
                conn.timeout = timeout
                if getattr(conn, "sock", None) is not None:
                    conn.sock.settimeout(timeout)
                conn.request("GET", request_target, headers=headers)
                response = conn.getresponse()
                body = response.read(max_bytes) if max_bytes else response.read()
                resp_headers = {k.casefold(): v for k, v in response.getheaders()}
                # `read(max_bytes)` 只取前 max_bytes：正文没读完就还池，剩余字节会
                # 被下一次请求当成"响应头"读走，整条连接从此错位（假 BadStatusLine /
                # 直接返回上一份 HTML）。所以"读完"是还池的必要条件，不只是 will_close。
                drained = bool(getattr(response, "isclosed", lambda: True)())
                if (not drained or response.will_close
                        or resp_headers.get("connection", "").casefold() == "close"):
                    _safe_close(conn)
                else:
                    self._put(key, conn)
                return response.status, resp_headers, body
            except _RECOVERABLE:                              # noqa: PERF203 - 只重试一次
                _safe_close(conn)
                # 只有"复用了旧连接"才值得偷偷换条新的再来一次；
                # 新连接都失败说明对方真的不可达，交给上层重试逻辑处理。
                if reused and attempt == 0:
                    continue
                raise
            except Exception:
                _safe_close(conn)
                raise
        raise KeepAliveError("连接重试后仍失败：%s" % url)


def _safe_close(conn) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:                                          # noqa: BLE001 - 关不上不影响结果
        pass
