"""aiohttp 处理器共用的薄工具（Wave 45A 收口）。

这些函数以前在 ``app.py`` / ``library_shared.py`` / ``pipeline_manager.py`` /
``review_sources_api.py`` / ``stage3_bridge.py`` / ``zotero_api.py`` /
``library_browse_api.py`` / ``library_adopt_api.py`` / ``task_runner.py`` 里各写
一份，行为早就靠"抄得像"维持一致。现在只有这一份实现，各模块按原名导入（
``from .http_utils import json_response as _json``），既有外部 import 与测试
一句都不用改。

只依赖标准库 + aiohttp + ``litman.db``，不反向导入任何 server 模块——所以不会
制造循环导入。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import web

from ..db import DatabaseError
from . import db_access


class BadJsonError(ValueError):
    """Request body 不是合法 JSON 对象；由调用方决定翻成哪种错误类型。"""


def json_response(payload: dict, status: int = 200, *,
                  cache: bool = False) -> web.Response:
    """JSON 响应；默认 ``Cache-Control: no-store``（界面数据不该被缓存）。"""
    headers = {"Cache-Control": "no-store"} if not cache else {}
    return web.json_response(payload, status=status, headers=headers)


async def read_json_dict(request: web.Request) -> dict:
    """解析请求体成一个 dict；空体算 ``{}``，非法/非对象抛 :class:`BadJsonError`。"""
    if not request.can_read_body:
        return {}
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        raise BadJsonError("E_BAD_JSON") from None
    if not isinstance(payload, dict):
        raise BadJsonError("E_BAD_JSON")
    return payload


async def read_json(request: web.Request) -> dict:
    """同 :func:`read_json_dict`，但直接回 aiohttp 的 400 ``E_BAD_JSON``。"""
    try:
        return await read_json_dict(request)
    except BadJsonError:
        raise web.HTTPBadRequest(text=json.dumps(
            {"ok": False, "error": "E_BAD_JSON"}, ensure_ascii=False),
            content_type="application/json") from None


def truthy(value) -> bool:
    """查询参数/JSON 标志：只有显式的 yes 才是 yes（``True`` 也算）。"""
    if value is True:
        return True
    if value is None or value is False:
        return False
    return str(value).strip().casefold() in ("1", "true", "yes", "on")


def db_status(error: DatabaseError) -> int:
    """``E_DB_LOCKED`` → 409（忙），其余数据库错误 → 503。"""
    return 409 if getattr(error, "code", "") == "E_DB_LOCKED" else 503


def db_failure(error: DatabaseError) -> web.Response:
    """把 :class:`DatabaseError` 折成统一的失败响应（带 ``busy`` 标志）。"""
    return json_response({"ok": False, "error": error.code, "detail": error.detail,
                          "busy": error.code == "E_DB_LOCKED"}, db_status(error))


def library_roots(root: Path) -> list:
    """Registered library roots, read through a short read-only connection.

    任何失败（DB 忙、库损坏、文件不在）都回空列表：调用方只用它做诊断展示，
    为了一个诊断字段把整个响应打成 500 不划算。
    """
    try:
        with db_access.short_readonly_db(root) as database:
            rows = database._conn.execute(
                "SELECT root_path FROM libraries ORDER BY id").fetchall()
        return [str(row[0]) for row in rows if str(row[0] or "").strip()]
    except Exception:  # noqa: BLE001 - diagnostics最近似答案即可
        return []


def utc_now_z() -> str:
    """秒级 UTC 时间戳（``...Z``）；用于任务/会话记录。"""
    return datetime.now(timezone.utc).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


def utc_now_ms() -> str:
    """毫秒级 UTC 时间戳；``cancel_elapsed_ms`` 是秒表，需要毫秒精度。"""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


__all__ = [
    "BadJsonError",
    "db_failure",
    "db_status",
    "json_response",
    "library_roots",
    "read_json",
    "read_json_dict",
    "truthy",
    "utc_now_ms",
    "utc_now_z",
]
