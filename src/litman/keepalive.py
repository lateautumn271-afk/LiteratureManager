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

# 跨主机重定向时必须剥掉的请求头。Wiley TDM 的令牌只对 ``api.wiley.com`` 有效，
# 而它常 302 跳到外部 PDF 存储域（如 ``onlinelibrary.wiley.com`` / CDN）；Elsevier
# 也会跳到 ``pdf.sciencedirectassets.com``。不剥就等于把机构凭证交给第三方域。
# 除 ``authorization`` 外的键都是 V2.9 新增的；``cookie`` 一并剥掉。
SENSITIVE_REDIRECT_HEADERS = frozenset({
    "authorization", "wiley-tdm-client-token", "x-els-apikey", "x-els-insttoken",
    "x-api-key", "cookie",
})


class KeepAliveError(RuntimeError):
    """池层面的终态错误（重定向过多等）。"""


# ---- 重定向作用域的 Cookie 传播 ------------------------------------------ #
# 为什么需要：SpringerLink 在校园网里对 ``/content/pdf/<doi>.pdf`` 会先 302 到
# 同主机的一个"设置会话"地址，再用 ``Set-Cookie`` 换来回 ``200 application/pdf``；
# 不带 Cookie 则被踢到 ``?error=cookies_not_supported``。但跨主机重定向一律剥
# Cookie 的规则不能放——所以按"同站"判定，且 Cookie 只在**单次请求内**存活。
#
# 这些是常见的两段公共后缀：``a.co.uk`` 与 ``b.co.uk`` 不是同站，必须当成第三方。
_PUBLIC_SUFFIXES = frozenset({
    "co.uk", "org.uk", "ac.uk", "gov.uk", "me.uk", "net.uk", "sch.uk",
    "com.au", "net.au", "org.au", "edu.au",
    "co.jp", "ac.jp", "or.jp", "ne.jp",
    "co.nz", "org.nz", "ac.nz",
    "com.cn", "edu.cn", "org.cn", "net.cn", "gov.cn",
    "com.br", "com.mx", "com.ar", "com.tw", "com.hk", "com.sg",
    "co.kr", "ac.kr", "co.za", "com.tr", "com.ua", "co.il", "com.ru",
})


def registrable_suffix(host: str) -> str:
    """取可注册的两段后缀：``link.springer.com`` → ``springer.com``。"""
    labels = [part for part in str(host or "").casefold().strip(".").split(".") if part]
    if len(labels) < 2:
        return ""
    return ".".join(labels[-2:])


def same_site_hosts(from_host: str, to_host: str) -> bool:
    """两个主机是否属于同一"站"（同主机，或共享非公共后缀的两段域名）。"""
    left, right = str(from_host or "").casefold(), str(to_host or "").casefold()
    if not left or not right:
        return False
    if left == right:
        return True
    suffix = registrable_suffix(left)
    if not suffix or suffix != registrable_suffix(right):
        return False
    return suffix not in _PUBLIC_SUFFIXES


def _host_matches(host: str, domain: str) -> bool:
    host, domain = str(host or "").casefold(), str(domain or "").casefold().lstrip(".")
    if not host or not domain:
        return False
    return host == domain or host.endswith("." + domain)


def _parse_set_cookie(raw_value: str) -> tuple | None:
    """``name=value; Path=/; Domain=.springer.com`` → ``(name, value, domain)``。"""
    head, _, attributes = str(raw_value or "").partition(";")
    name, separator, value = head.partition("=")
    name = name.strip()
    if not separator or not name:
        return None
    domain = ""
    expired = False
    for attribute in attributes.split(";"):
        key, _, attribute_value = attribute.partition("=")
        key = key.strip().casefold()
        if key == "domain":
            domain = attribute_value.strip().lstrip(".").casefold()
        elif key == "max-age" and attribute_value.strip() == "0":
            expired = True
    if expired:
        return None
    return name, value.strip(), domain


def cookies_for_target(raw_headers, *, from_host: str, to_host: str) -> str:
    """本跳 ``Set-Cookie`` 里属于目标域的 Cookie，拼成 ``Cookie`` 头的值。

    目标与来源同主机时，host-only Cookie（没有 ``Domain`` 属性）也带上；换成同站
    的兄弟主机（``link.springer.com`` → ``idp.springer.com``）时只带显式声明了
    ``Domain`` 且匹配目标域的，绝不把 host-only Cookie 送给别的 host。
    """
    pairs: list[str] = []
    seen: set[str] = set()
    same_host = str(from_host or "").casefold() == str(to_host or "").casefold()
    for key, value in raw_headers or ():
        if str(key).casefold() != "set-cookie":
            continue
        parsed = _parse_set_cookie(value)
        if parsed is None:
            continue
        name, cookie_value, domain = parsed
        folded = name.casefold()
        if folded in seen:
            continue
        if domain:
            if not _host_matches(to_host, domain):
                continue
        elif not same_host:
            continue
        seen.add(folded)
        pairs.append("%s=%s" % (name, cookie_value))
    return "; ".join(pairs)


def _carry_cookies(headers: dict, raw_headers, *, from_host: str, to_host: str) -> dict:
    """把同站 Cookie 合并进下一跳请求头；非同站原样返回（Cookie 已被剥离）。"""
    if not same_site_hosts(from_host, to_host):
        return headers
    carried = cookies_for_target(raw_headers, from_host=from_host, to_host=to_host)
    if not carried:
        return headers
    existing = ""
    for key, value in headers.items():
        if str(key).casefold() == "cookie":
            existing = str(value)
            break
    merged = {key: value for key, value in headers.items()
              if str(key).casefold() != "cookie"}
    merged["Cookie"] = ("%s; %s" % (existing, carried)) if existing else carried
    return merged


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

        跨主机重定向会**剥掉全部 :data:`SENSITIVE_REDIRECT_HEADERS`**：凭据只发给
        它本来要去的那个主机（Wiley TDM 的 302 常常跳到外部存储域）。
        """
        merged = {"User-Agent": USER_AGENT, "Connection": "keep-alive",
                  "Accept-Encoding": "identity"}
        merged.update({str(k): str(v) for k, v in (headers or {}).items()})
        current = url
        for _hop in range(MAX_REDIRECTS + 1):
            raw_headers: list = []
            status, resp_headers, body = self._request_once(
                current, merged, timeout, max_bytes, raw_headers)
            location = resp_headers.get("location") or ""
            if status in _REDIRECT_CODES and location:
                target = urllib.parse.urljoin(current, location)
                _, old_scheme, old_host, old_port = _split(current)
                _, new_scheme, new_host, new_port = _split(target)
                if (new_scheme, new_host, new_port) != (old_scheme, old_host, old_port):
                    merged = {k: v for k, v in merged.items()
                              if k.lower() not in SENSITIVE_REDIRECT_HEADERS}
                # 同站重定向把本跳 Set-Cookie 带过去（单次请求作用域）；
                # 非同站时上面的剥离已经生效，这里不会再写回任何 Cookie。
                merged = _carry_cookies(merged, raw_headers,
                                        from_host=old_host, to_host=new_host)
                current = target
                continue
            return status, resp_headers, body
        raise KeepAliveError("重定向超过 %d 次：%s" % (MAX_REDIRECTS, url))

    def _request_once(self, url: str, headers: dict, timeout: float,
                      max_bytes: int | None, raw_headers: list | None = None) -> tuple:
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
                raw_list = response.getheaders()
                if raw_headers is not None:
                    # 原始头列表必须保留重复项：``dict`` 合并会把多条 Set-Cookie
                    # 压成一条，Cookie 传播就只剩最后一个。
                    raw_headers.extend(raw_list)
                resp_headers = {k.casefold(): v for k, v in raw_list}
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

    # ------------------------------------------------------------------ #
    # 流式请求（PDF 落盘用：不能把整个响应体读进内存）
    # ------------------------------------------------------------------ #
    def open_stream(self, url: str, *, headers: dict | None = None,
                    timeout: float = 15.0):
        """GET 一个 URL 并返回可 ``with`` 的流式响应；最多跟随 5 跳重定向。

        与 :meth:`request` 的区别是**不预读正文**：连接直到 ``close()`` 才决定
        是否还池，这对"下载中途发现是 HTML 就得立刻停手"的 PDF 路径是必须的。
        跨主机重定向同样剥掉 :data:`SENSITIVE_REDIRECT_HEADERS`。
        """
        merged = {"User-Agent": USER_AGENT, "Connection": "keep-alive",
                  "Accept-Encoding": "identity"}
        merged.update({str(k): str(v) for k, v in (headers or {}).items()})
        current = url
        for _hop in range(MAX_REDIRECTS + 1):
            stream = self._stream_once(current, merged, timeout)
            location = stream.headers.get("location") or ""
            if stream.status in _REDIRECT_CODES and location:
                target = urllib.parse.urljoin(current, location)
                _, old_scheme, old_host, old_port = _split(current)
                _, new_scheme, new_host, new_port = _split(target)
                # 重定向响应体一个字节都没读：直接弃用这条连接，绝不还池。
                stream.discard()
                if (new_scheme, new_host, new_port) != (old_scheme, old_host, old_port):
                    merged = {k: v for k, v in merged.items()
                              if k.lower() not in SENSITIVE_REDIRECT_HEADERS}
                merged = _carry_cookies(merged, getattr(stream, "raw_headers", ()),
                                        from_host=old_host, to_host=new_host)
                current = target
                continue
            return stream
        raise KeepAliveError("重定向超过 %d 次：%s" % (MAX_REDIRECTS, url))

    def _stream_once(self, url: str, headers: dict, timeout: float):
        parts, scheme, host, port = _split(url)
        if scheme not in ("http", "https"):
            raise KeepAliveError("只支持 http/https：%s" % url)
        key = (scheme, host, port, self.proxy_url)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        request_target = path
        if self.proxy_url and scheme == "http":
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
                # 注意：这里**不**读正文，也不还池——连接的所有权交给 _PooledStream。
                return _PooledStream(pool=self, key=key, conn=conn, response=response)
            except _RECOVERABLE:                              # noqa: PERF203 - 只重试一次
                _safe_close(conn)
                if reused and attempt == 0:
                    continue
                raise
            except Exception:
                _safe_close(conn)
                raise
        raise KeepAliveError("连接重试后仍失败：%s" % url)


class _Headers(dict):
    """大小写不敏感的响应头视图（``urllib`` 的 ``response.headers`` 语义）。"""

    def __init__(self, items=()) -> None:
        super().__init__((str(key).casefold(), str(value)) for key, value in items)

    def get(self, key, default=None):                      # noqa: D102 - 与 dict 同义
        return super().get(str(key).casefold(), default)

    def __getitem__(self, key):
        return super().__getitem__(str(key).casefold())

    def __contains__(self, key):
        return super().__contains__(str(key).casefold())


class _PooledStream:
    """``KeepAlivePool.open_stream`` 的返回值：``urllib`` 响应的最小兼容子集。

    还池铁律：只有「正文已读完 + 服务端没说 close + 读的过程中没出错」三者同时成立，
    连接才允许回到池里。任何一条不满足都必须真正关闭——半读的连接一旦被下一个请求
    复用，残余字节会被当成响应头读走（403 未读正文、HTML 提前停手都属于这一类）。
    """

    def __init__(self, *, pool, key, conn, response) -> None:
        self._pool = pool
        self._key = key
        self._conn = conn
        self._response = response
        self.status = getattr(response, "status", 200)
        # 原始头列表（保留重复项）：重定向时按它传播同站 Cookie。
        self.raw_headers = list(response.getheaders())
        self.headers = _Headers(self.raw_headers)
        self._read_failed = False
        self._closed = False

    # -- 读取 ----------------------------------------------------------- #
    def read(self, amt=None):
        try:
            if amt is None:
                return self._response.read()
            return self._response.read(amt)
        except BaseException:
            self._read_failed = True
            raise

    def discard(self) -> None:
        """显式声明"这条连接的正文不要了"，关闭且绝不还池。"""
        self._read_failed = True
        self.close()

    # -- 生命周期 ------------------------------------------------------- #
    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        conn, self._conn = self._conn, None
        if conn is None:
            return
        response = self._response
        drained = bool(getattr(response, "isclosed", lambda: False)())
        reusable = (drained and not self._read_failed
                    and not getattr(response, "will_close", False)
                    and (self.headers.get("connection") or "").casefold() != "close")
        if reusable:
            self._pool._put(self._key, conn)
            return
        try:
            response.close()
        except Exception:                                  # noqa: BLE001 - 关不上不影响结果
            pass
        _safe_close(conn)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            # 调用方在处理正文时抛异常：这条连接同样不可信。
            self._read_failed = True
        self.close()
        return False


def _safe_close(conn) -> None:
    if conn is None:
        return
    try:
        conn.close()
    except Exception:                                          # noqa: BLE001 - 关不上不影响结果
        pass
