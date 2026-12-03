"""Loopback-only access control for the local UI backend (V3.0-M1).

Threat model
------------
The server exists so a WebView2 window can talk to Python. Nothing else on the
machine, and certainly nothing off the machine, may use it:

* it binds ``127.0.0.1`` on a random free port (never ``0.0.0.0``);
* every start mints a fresh 256-bit session token (``secrets.token_urlsafe(32)``)
  that is never logged and never written to disk;
* the ``Host`` header must be exactly ``127.0.0.1:<port>`` (defeats DNS
  rebinding: a rebinding attack keeps the socket but sends its own hostname);
* an ``Origin`` header, when present, must be exactly ``http://127.0.0.1:<port>``
  (defeats cross-site requests from any other page);
* every ``/api/*`` call must carry the token in ``X-Litman-Token``;
* WebSocket upgrades re-check both the token (query string) and the Origin
  before ``prepare()``, because a WS handshake is a GET that browsers do not
  preflight.

The token reaches the frontend through a ``<meta name="litman-token">`` tag
injected server-side into ``index.html`` — never through an inline script, so
``script-src 'self'`` stays strict.
"""

from __future__ import annotations

import json
import re
import secrets
from typing import Iterable

from aiohttp import web

TOKEN_HEADER = "X-Litman-Token"
TOKEN_QUERY = "token"

CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "font-src 'self' data:; "
    "connect-src 'self' http://127.0.0.1:* ws://127.0.0.1:*; "
    "object-src 'none'; frame-ancestors 'none'"
)

ACCESS_DENIED = "E_ACCESS_DENIED"

# A generated token is 43 chars of URL-safe base64. Anything else that reaches
# the injection point is escaped rather than trusted.
_TOKEN_SHAPE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_META_TAG = re.compile(r"<meta\s+name=[\"']litman-token[\"'][^>]*>", re.I)


class AccessGuard:
    """Holds the session token and the bound loopback origin."""

    def __init__(self, token: str | None = None) -> None:
        self._token = token or secrets.token_urlsafe(32)
        self.port: int | None = None

    # -- identity ----------------------------------------------------------

    @property
    def token(self) -> str:
        """The live session token. Callers must never log this value."""
        return self._token

    @property
    def host(self) -> str:
        return "127.0.0.1:%d" % (self.port or 0)

    @property
    def origin(self) -> str:
        return "http://%s" % self.host

    def bind(self, port: int) -> "AccessGuard":
        if not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("port must be a bound TCP port")
        self.port = port
        return self

    # -- checks ------------------------------------------------------------

    def host_ok(self, value: str | None) -> bool:
        if self.port is None or not value:
            return False
        return value.strip().casefold() == self.host

    def origin_ok(self, value: str | None) -> bool:
        """``None`` is allowed for non-browser clients; a wrong value is not."""
        if value is None:
            return True
        if self.port is None:
            return False
        return value.strip().rstrip("/").casefold() == self.origin

    def token_ok(self, value: str | None) -> bool:
        if not value:
            return False
        return secrets.compare_digest(str(value), self._token)


def _deny(status: int, detail: str) -> web.Response:
    return web.json_response(
        {"ok": False, "error": ACCESS_DENIED, "detail": detail},
        status=status,
        headers={"Cache-Control": "no-store"},
    )


def _apply_security_headers(response: web.StreamResponse) -> None:
    if response.prepared:
        return
    response.headers.setdefault("Content-Security-Policy", CSP_POLICY)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Frame-Options", "DENY")


def make_middleware(guard: AccessGuard, *, api_prefixes: Iterable[str] = ("/api/",)):
    prefixes = tuple(api_prefixes)

    @web.middleware
    async def guard_middleware(request: web.Request, handler):
        if not guard.host_ok(request.headers.get("Host")):
            return _deny(403, "host not allowed")
        if not guard.origin_ok(request.headers.get("Origin")):
            return _deny(403, "origin not allowed")
        if request.path.startswith(prefixes) and not guard.token_ok(
                request.headers.get(TOKEN_HEADER)):
            return _deny(401, "missing or invalid token")

        response = await handler(request)
        _apply_security_headers(response)
        return response

    return guard_middleware


def inject_token(html: str, token: str) -> str:
    """Insert the session token as a ``<meta>`` tag; idempotent and escaped."""
    if _META_TAG.search(html):
        return _META_TAG.sub(
            '<meta name="litman-token" content="%s">' % _escape(token), html, count=1)
    tag = '<meta name="litman-token" content="%s">' % _escape(token)
    lowered = html.lower()
    head_at = lowered.find("<head")
    if head_at >= 0:
        close = lowered.find(">", head_at)
        if close >= 0:
            return html[:close + 1] + "\n    " + tag + html[close + 1:]
    return tag + "\n" + html


def _escape(value: str) -> str:
    if _TOKEN_SHAPE.match(value):
        return value
    return (value.replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def parse_json_body(payload: dict | list) -> str:
    return json.dumps(payload, ensure_ascii=False)
