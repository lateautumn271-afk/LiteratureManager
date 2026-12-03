"""Local-only HTTP/WS backend for the v3.0 desktop GUI (V3.0-M1).

Every socket opened by this package binds ``127.0.0.1`` on an ephemeral port.
There is no outbound network access anywhere in the shell.
"""

from .app import ServerHandle, create_app, start_server
from .auth import ACCESS_DENIED, CSP_POLICY, TOKEN_HEADER, AccessGuard

__all__ = [
    "ACCESS_DENIED",
    "CSP_POLICY",
    "TOKEN_HEADER",
    "AccessGuard",
    "ServerHandle",
    "create_app",
    "start_server",
]
