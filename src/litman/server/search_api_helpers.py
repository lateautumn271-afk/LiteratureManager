"""Wave 54 检索 API 的纯辅助（私有模块，由 ``search_api`` 导入）。

只做请求体归一化、历史条目构造、预设视图与「验真 → 落盘 → 写历史」组合；
不含任何路由定义，方便单测直接覆盖这些纯函数。
"""
from __future__ import annotations

import asyncio
import socket
from pathlib import Path

from aiohttp import web

from ..discovery.search_ai import (effective_web_ai_presets, read_search_brief,
                                   record_search_history, resolve_web_ai_site,
                                   update_search_brief_submission)
from ..discovery.search_engine import SearchParams, verify_ai_search_result
from ..pipeline.discovery_store import DiscoverySessionStore
from ..portable import init_portable_root, load_config
from .http_utils import json_response as _json

PARAM_KEYS = ("query", "mode", "year_from", "year_to", "work_types", "language",
              "quality_tier", "target_count", "author", "journal", "sources")


def bad(code: str, detail: str = "", status: int = 400) -> web.Response:
    return _json({"ok": False, "error": code, "detail": detail}, status)


def build_params(data: dict) -> SearchParams:
    if not isinstance(data, dict):
        raise ValueError("params 必须是对象")
    clean = {key: data[key] for key in PARAM_KEYS if key in data and data[key] is not None}
    if not str(clean.get("query") or "").strip():
        raise LookupError("E_QUERY_REQUIRED")
    try:
        return SearchParams(**clean)
    except (TypeError, ValueError) as exc:
        raise ValueError(str(exc)) from None


def params_from(body: dict, root: Path, *, required: bool = False):
    """请求体里的 params（嵌套或平铺）；缺 query 时回退到 ``search_brief.json``。"""
    raw = body.get("params")
    data = dict(raw) if isinstance(raw, dict) else {
        key: body[key] for key in PARAM_KEYS if key in body and body[key] is not None}
    if str(data.get("query") or "").strip():
        return build_params(data)
    brief_id = str(body.get("brief_id") or "").strip()
    if brief_id or not data:
        brief = read_search_brief(root, brief_id)
        if brief and isinstance(brief.get("params"), dict):
            merged = dict(brief["params"])
            merged.update(data)
            return build_params(merged)
    if required:
        raise LookupError("E_QUERY_REQUIRED")
    return None


def params_error(exc: Exception) -> web.Response:
    if isinstance(exc, LookupError):
        return bad("E_QUERY_REQUIRED", "query 不能为空")
    return bad("E_PARAMS", str(exc)[:300])


def history_entry(mode: str, params: SearchParams, result: dict, *, source: str,
                  extra: dict | None = None) -> dict:
    meta = result.get("search_meta") if isinstance(result.get("search_meta"), dict) else {}
    session = result.get("session") if isinstance(result.get("session"), dict) else {}
    entry = {"session_id": str(result.get("session_id") or ""), "mode": mode,
             "source": source, "query": params.query,
             "summary": str(result.get("summary") or meta.get("summary") or "")[:300],
             "cnki_query": str(result.get("cnki_query") or meta.get("cnki_query") or ""),
             "quality_tier": params.quality_tier, "target_count": params.target_count,
             "stats": result.get("stats") or meta.get("stats") or {},
             "session_status": str(session.get("status") or "")}
    for key, value in (extra or {}).items():
        if value not in (None, "", [], {}):
            entry[key] = value
    return entry


def presets_payload(config) -> dict:
    custom = list(getattr(config, "web_ai_sites", []) or []) if config is not None else []
    presets = effective_web_ai_presets(custom)
    default_id = str(getattr(config, "web_ai_default_id", "") or "") if config is not None else ""
    return {"ok": True, "presets": presets, "default_id": default_id,
            "custom": [item for item in presets if not item.get("builtin")],
            "builtin_ids": [item["id"] for item in presets if item.get("builtin")]}


def port_of(body: dict, config) -> int:
    raw = body.get("port") if isinstance(body, dict) else None
    if raw in (None, ""):
        raw = getattr(config, "campus_chrome_port", None) or 9333
    try:
        return int(raw)
    except (TypeError, ValueError):
        return -1


def site_key_of(body: dict):
    """``site``（对象）优先，否则取 ``site_id``（字符串）。"""
    if isinstance(body.get("site"), dict):
        return body["site"]
    return str(body.get("site_id") or "")


def resolve_site(body: dict, config):
    """把请求体里的站点解析成自定义/内置预设；未知返回 None。"""
    site_key = site_key_of(body)
    if not site_key:
        return None
    custom = list(getattr(config, "web_ai_sites", []) or []) if config is not None else []
    return resolve_web_ai_site(site_key, custom)


def load_config_fallback(root: Path):
    """无 ``config_getter`` 注入时从便携根读取配置；失败按无配置处理。"""
    try:
        return load_config(init_portable_root(root))
    except Exception:  # noqa: BLE001 - 配置不可用按"无自定义站点"处理
        return None


async def verify_and_record(portable_root: Path, params: SearchParams, parsed: dict, *,
                            source: str, brief_id: str = "", extra: dict | None = None,
                            http_get=None, http_get_json=None):
    """AI 候选 → 服务端验真 → 写 Discovery 会话 → 回填简报 → 记历史。

    返回 ``(result, session_id, history_entry)``；异常由调用方折成 500。
    """
    store = DiscoverySessionStore(portable_root)
    result = await asyncio.to_thread(
        verify_ai_search_result, parsed, params, store=store,
        http_get=http_get, http_get_json=http_get_json)
    session_id = str(result.get("session_id") or "")
    if brief_id:
        await asyncio.to_thread(update_search_brief_submission, portable_root, brief_id,
                                session_id)
    merged = {"parse_mode": parsed.get("parse_mode") or "", "brief_id": brief_id}
    merged.update(extra or {})
    entry = history_entry("ai", params, result, source=source, extra=merged)
    await asyncio.to_thread(record_search_history, portable_root, entry)
    return result, session_id, entry


def port_probe(port: int) -> bool:
    """``127.0.0.1:port`` 是否有监听（只探本机回环，不连任何外部主机）。"""
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.25):
            return True
    except OSError:
        return False


def default_chrome_launcher(root: Path, port: int) -> dict:
    """用 Stage-3 同一套逻辑拉起专用校园网 Chrome（拒绝 9222）。"""
    from .stage3_bridge import Stage3Bridge
    bridge = Stage3Bridge(root)
    status = bridge._status()
    if status.get("chrome_running"):
        return {"ok": True, "already_running": True, "port": port}
    plan = bridge._plan(status)
    plan.download_dir.mkdir(parents=True, exist_ok=True)
    plan.profile_dir.mkdir(parents=True, exist_ok=True)
    bridge.launch(plan)
    return {"ok": True, "already_running": False, "port": port}


async def ensure_chrome_running(root: Path, port: int, *, launcher=None, probe=None,
                                sleep_fn=None, timeout: float = 5.0) -> bool:
    """端口未就绪时拉起专用 Chrome，轮询最多 ``timeout`` 秒直到端口打开。"""
    check = probe or port_probe
    try:
        if check(port):
            return True
    except Exception:  # noqa: BLE001
        pass
    launch = launcher if launcher is not None else (
        lambda number: default_chrome_launcher(root, number))
    try:
        await asyncio.to_thread(launch, port)
    except Exception:  # noqa: BLE001
        return False
    sleep = sleep_fn or asyncio.sleep
    for _ in range(max(1, int(round(float(timeout) / 0.3)))):
        try:
            if check(port):
                return True
        except Exception:  # noqa: BLE001
            pass
        await sleep(0.3)
    try:
        return bool(check(port))
    except Exception:  # noqa: BLE001
        return False


__all__ = [
    "PARAM_KEYS", "bad", "build_params", "default_chrome_launcher",
    "ensure_chrome_running", "history_entry", "load_config_fallback",
    "params_error", "params_from", "port_of", "port_probe", "presets_payload",
    "resolve_site", "site_key_of", "verify_and_record",
]
