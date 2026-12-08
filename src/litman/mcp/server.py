"""A pure-standard-library MCP server over ``stdio`` (V3.4 Wave 21).

Why hand-rolled instead of the official ``mcp`` package: the portable build must
gain **zero** new dependencies. ``mcp`` pulls ``pydantic`` (Rust wheels, tens of
MB) and ``anyio``/``starlette`` for an HTTP transport we never use. The protocol
needed here is four methods and newline-delimited JSON, which is ~200 lines of
``json`` + ``sys``.

Three contract points that the desktop shell depends on:

* **stdout is sacred.** Only JSON-RPC frames are written there. Logs, warnings
  and tracebacks go to ``stderr`` — a single banner line would corrupt the very
  first ``initialize`` frame and the client would report "server failed to start".
* **A tool failure is a result, not a crash.** ``tools/call`` returns
  ``{"content": [...], "isError": true}`` with a stable code; the process keeps
  serving.
* **Streams and dependencies are injectable.** ``stdin``/``stdout``/``stderr`` as
  text or binary streams plus a :class:`ToolContext`, so the whole handshake runs
  in a unit test with ``io.StringIO`` and no subprocess.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

from .. import __version__
from .tools import TOOL_MAP, ToolContext, ToolError, tool_descriptors

#: Newest first. ``initialize`` echoes the client's choice when we speak it.
PROTOCOL_VERSIONS = ("2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = PROTOCOL_VERSIONS[0]

SERVER_NAME = "literature-manager"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_MISSING = object()


class RpcError(RuntimeError):
    """A JSON-RPC level failure (as opposed to a tool level one)."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class MCPServer:
    """One stdio session. Construct, then :meth:`serve_forever`."""

    def __init__(self, portable_root: Path | str, *,
                 stdin: Any = None, stdout: Any = None, stderr: Any = None,
                 context: ToolContext | None = None,
                 tools: dict | None = None) -> None:
        self.context = context or ToolContext(Path(portable_root))
        self.tools = dict(tools or TOOL_MAP)
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        self.stderr = stderr if stderr is not None else sys.stderr
        self.initialized = False
        self.client_protocol = ""
        self.closed = False

    # -- transport ---------------------------------------------------------

    def _write(self, payload: dict) -> None:
        """Exactly one UTF-8 JSON frame plus ``\\n``; never anything else."""
        data = (json.dumps(payload, ensure_ascii=False,
                           separators=(",", ":")) + "\n").encode("utf-8")
        buffer = getattr(self.stdout, "buffer", None)
        if buffer is not None:
            # Binary write avoids Windows' ``\n`` → ``\r\n`` translation, which a
            # strict frame reader would otherwise see as two bytes of payload.
            buffer.write(data)
            buffer.flush()
            return
        try:
            self.stdout.write(data.decode("utf-8"))
            self.stdout.flush()
        except (OSError, ValueError):
            self.closed = True

    def log(self, message: str) -> None:
        try:
            self.stderr.write("litman mcp: %s\n" % message)
            self.stderr.flush()
        except (OSError, ValueError, AttributeError):
            pass

    # -- protocol ----------------------------------------------------------

    def _error(self, message_id, code: int, message: str, data: Any = None) -> dict:
        error = {"code": int(code), "message": str(message)}
        if data is not None:
            error["data"] = data
        return {"jsonrpc": "2.0", "id": message_id, "error": error}

    def _tool_error_result(self, code: str, detail: str) -> dict:
        payload = {"ok": False, "error": code, "detail": detail}
        return {"content": [{"type": "text",
                             "text": json.dumps(payload, ensure_ascii=False,
                                                separators=(",", ":"))}],
                "structuredContent": payload,
                "isError": True}

    def _initialize(self, params: dict) -> dict:
        requested = str(params.get("protocolVersion") or "").strip()
        chosen = requested if requested in PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        self.client_protocol = requested or chosen
        self.initialized = True
        return {
            "protocolVersion": chosen,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": __version__},
            "instructions": (
                "LiteratureManager 本地文献管理 MCP。只读工具用于检索书目与定位已归档 PDF；"
                "写工具只做元数据导入、受控 OA 下载、走 archive_verified 的归档与 Zotero "
                "导出/推送。不存在 apply / delete / scihub：破坏性操作必须在桌面端人工审批。"
            ),
        }

    def _call_tool(self, params: dict) -> dict:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise RpcError(INVALID_PARAMS, "params.name must be a tool name")
        tool = self.tools.get(name)
        if tool is None:
            raise RpcError(INVALID_PARAMS, "Unknown tool: %s" % name,
                           data={"known": sorted(self.tools)})
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            raise RpcError(INVALID_PARAMS, "params.arguments must be an object")
        try:
            payload = tool.handler(self.context, arguments)
        except ToolError as exc:
            return self._tool_error_result(exc.code, exc.detail)
        except Exception as exc:  # noqa: BLE001 - the server must keep serving
            self.log("tool %s failed: %s: %s" % (name, type(exc).__name__, exc))
            return self._tool_error_result("E_MCP_TOOL",
                                           "%s: %s" % (type(exc).__name__, exc))
        if not isinstance(payload, dict):
            payload = {"ok": True, "result": payload}
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                          default=str)
        return {"content": [{"type": "text", "text": text}],
                "structuredContent": payload, "isError": False}

    def _dispatch(self, method: str, params: dict) -> dict:
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": tool_descriptors()}
        if method == "tools/call":
            return self._call_tool(params)
        if method in ("notifications/initialized", "notifications/cancelled",
                      "notifications/roots/list_changed"):
            return {}
        raise RpcError(METHOD_NOT_FOUND, "Method not found: %s" % method)

    def handle_line(self, raw: str | bytes) -> dict | None:
        """One frame in, one frame out (or ``None`` for a notification)."""
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        text = str(raw or "").strip()
        if not text:
            return None
        try:
            message = json.loads(text)
        except ValueError as exc:
            self.log("parse error: %s" % exc)
            return self._error(None, PARSE_ERROR, "Parse error")
        if not isinstance(message, dict):
            return self._error(None, INVALID_REQUEST,
                               "Invalid Request: frame must be a JSON object")

        message_id = message.get("id", _MISSING)
        is_notification = message_id is _MISSING
        method = message.get("method")
        params = message.get("params")
        if params is None:
            params = {}
        if not isinstance(method, str):
            if is_notification:
                return None
            return self._error(message_id, INVALID_REQUEST,
                               "Invalid Request: method must be a string")
        if not isinstance(params, dict):
            if is_notification:
                return None
            return self._error(message_id, INVALID_PARAMS,
                               "Invalid params: params must be an object")
        try:
            result = self._dispatch(method, params)
        except RpcError as exc:
            if is_notification:
                return None
            return self._error(message_id, exc.code, exc.message, exc.data)
        except Exception as exc:  # noqa: BLE001 - never kill the session
            self.log("internal error on %s: %s: %s" % (method, type(exc).__name__, exc))
            if is_notification:
                return None
            return self._error(message_id, INTERNAL_ERROR,
                               "Internal error: %s" % type(exc).__name__)
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": message_id, "result": result}

    # -- loop --------------------------------------------------------------

    def serve_forever(self) -> int:
        stream = self.stdin
        while not self.closed:
            try:
                line = stream.readline()
            except (OSError, ValueError) as exc:
                self.log("stdin read failed: %s" % exc)
                return 1
            if not line:
                break
            reply = self.handle_line(line)
            if reply is not None:
                self._write(reply)
        return 0


def serve_stdio(portable_root: Path | str, *,
                stdin: Any = None, stdout: Any = None, stderr: Any = None,
                context: ToolContext | None = None) -> int:
    """Entry point used by ``litman mcp`` and by the tests."""
    server = MCPServer(portable_root, stdin=stdin, stdout=stdout, stderr=stderr,
                       context=context)
    return server.serve_forever()


def handshake_document(portable_root: Path | str, *, protocol_version: str = "") -> dict:
    """A ready-made ``initialize`` response for docs and the settings card."""
    server = MCPServer(portable_root, stdin=io.StringIO(""), stdout=io.StringIO(),
                       stderr=io.StringIO())
    params = {"protocolVersion": protocol_version} if protocol_version else {}
    return server._initialize(params)
